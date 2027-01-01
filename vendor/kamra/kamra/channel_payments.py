# Copyright (c) 2026, HeyKoala and contributors
# For license information, please see license.txt

"""Who collects a channel booking's room money, and from when (HR-380).

A Channex revision says who takes the guest's money: the hotel
(`payment_collect` property, or none), the platform through a virtual card
it hands the hotel (`ota` + a card), or the platform itself, paying the
hotel by transfer (`ota` + `bank_transfer`). Kamra keeps that on the
Reservation (`ota_collect`), with the first day the hotel can charge it
(`ota_charge_from`) and the channel's last free-cancellation day
(`ota_free_cancel_until`), and reads it in the stay's balance, the deposit,
the check-in, the no-show fee and a channel cancel.

The hotel collects as soon as it can: a booking it collects is due the day
it comes in, not when the free cancellation ends. If the guest then cancels
in time, what was taken is given back from the folio (refund_folio_payment).
Kamra never stores or asks for card details.
"""

from __future__ import annotations

import json
import re
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal

import frappe
from frappe.utils import cint, flt, getdate
from frappe.model.document import Document

from kamra.authz import assert_property_access, require_perm
from kamra.guest_email import GUEST_EMAIL_FIELD
from kamra.lost_race import LOST
from kamra.reads import reads_only
from kamra.sold_terms import kept

COLLECTORS = ("Hotel", "Virtual card", "OTA")
# HR-423: the channel's own cancel penalties of a booking, as it sent them
# (JSON, kamra.channels.channex._penalties_of), for the hotel's copy of it.
# kamra_uy creates the field (kamra_uy.notifications.confirmation.FIELDS);
# without it, nothing is kept. Never ota_free_cancel_until for that: without
# a penalty it falls back to the hotel's own rule.
PENALTIES_FIELD = "uy_ota_cancel_penalties"
HOTEL, VIRTUAL_CARD, PLATFORM = COLLECTORS
# the ones the hotel charges (the guest at the desk, or the platform's card)
HOTEL_COLLECTS = (HOTEL, VIRTUAL_CARD)
# the guest paid the platform, whether it sends the money or a card to charge:
# what is given back of those nights is its refund, never the hotel's
PAID_TO_PLATFORM = (PLATFORM, VIRTUAL_CARD)
ENDED = ("Cancelled", "No Show")
OPEN = ("Confirmed",)  # a sale that waits as a request has no room yet: nothing to charge
LIST_CAP = 200  # the bookings «Hoy» shows (to_collect), counted once the ones with nothing to show are left out
THE_GROUPS = "group:"  # a «Hoy» line of what the bill of a group still lacks (_asked_by_the_group): no folio
THEIR_OWN = "guest:"  # a «Hoy» line of what the guest owes of their own, the platform's card not gone through (_lines_of): no folio
OUTSIDE = "outside:"  # a «Hoy» line of the guest's own money outside Kamra's bills, to give back (_lines_of): no folio
_CENT = 0.005
_CHANGE = 1.0  # what a payment in another currency may leave over on a bill: nobody is given it back


# --- the rules (pure) ------------------------------------------------------------

# channels that always collect the guest's money themselves, whatever the
# revision says (D-S4-4: Airbnb pays the hotel out; Channex sends "AirBNB")
PLATFORM_ALWAYS = ("Airbnb",)
# channels that collect it unless the revision says `property`: one that says
# nothing was paid there, so the guest is never asked to pay again
PLATFORM_UNLESS_SAID = ("Despegar",)
# channels whose virtual card brings the price less their commission: the
# commission goes on the bill as paid by the platform (_card_fee)
NET_CARD = ("Despegar",)
# a card charged within this part of the price of what was expected is charged
# whole: the commission takes the difference
NET_CARD_BAND = 0.05


def platform_keeps(res) -> bool:
	"""Whether the guest pays the hotel and the platform had already charged them its
	commission: what it sent is the price without it (channel_manager._at_sale_price).
	`res`, a booking or a row with its ota_collect, channel and ota_sent."""
	if res.get("ota_collect") != HOTEL or not _nets_commission(res):
		return False
	from kamra.channel_manager import sent_by_platform
	return flt(sent_by_platform(res).get("net")) > 0


def paid_there(res) -> bool:
	"""Whether the guest paid the platform the nights, whole or in part
	(platform_keeps): no company nor group pays them then. `res` as there."""
	return res.get("ota_collect") in PAID_TO_PLATFORM or platform_keeps(res)


def collector_of(payment_collect: str | None, payment_type: str | None,
                 channel: str | None = None) -> str:
	"""R1: `ota` + `bank_transfer` -> the platform collects and pays the hotel;
	`ota` with a card (or none) -> the hotel charges the platform's virtual
	card; `property` or nothing -> the hotel collects from the guest. Airbnb
	always collects itself (D-S4-4). Despegar collects unless the revision says
	`property`: anything else, or nothing, reads as `ota`."""
	collect = (payment_collect or "").strip().lower()
	if channel:
		from kamra.channel_manager import canonical_channel
		site = canonical_channel(channel)
		if site in PLATFORM_ALWAYS:
			return PLATFORM
		if site in PLATFORM_UNLESS_SAID and collect != "property":
			collect = "ota"
	if collect == "ota":
		if (payment_type or "").strip().lower() == "bank_transfer":
			return PLATFORM
		return VIRTUAL_CARD
	return HOTEL


def charge_from_of(collector: str, check_in, booked_on) -> date | None:
	"""R2: the first day the hotel can charge. Its own guest, the day the
	booking came in (D-HR-95: as soon as possible); the virtual card, the
	arrival (the card's real date only reaches PCI partners); the platform,
	never."""
	if collector == HOTEL:
		return getdate(booked_on) if booked_on else None
	if collector == VIRTUAL_CARD:
		return getdate(check_in) if check_in else None
	return None


def _utc_instant(value: str) -> datetime | None:
	"""An ISO instant from Channex (UTC, with or without the offset)."""
	from zoneinfo import ZoneInfo
	text = str(value).strip().replace("Z", "+00:00")
	try:
		at = datetime.fromisoformat(text)
	except ValueError:
		return None
	if at.tzinfo is None:
		at = at.replace(tzinfo=ZoneInfo("UTC"))
	return at


def free_cancel_until_of(penalty_from: str | None, check_in, free_cancel_days: int | None,
                         booked_on, tz: str | None) -> date | None:
	"""R2b: the last day the guest cancels free. From the channel's first
	charged cancel penalty (the local day, in the property's zone, of the
	second before it starts); without one, Kamra's own rule (free while
	there are at least free_cancel_days to the arrival). None when the
	booking was never free to cancel (non-refundable) or a fact is missing."""
	booked = getdate(booked_on) if booked_on else None
	if penalty_from:
		start = _utc_instant(penalty_from)
		if start is None:
			return None
		from zoneinfo import ZoneInfo
		try:
			zone = ZoneInfo((tz or "").strip() or "UTC")
		except Exception:
			zone = ZoneInfo("UTC")
		until = (start - timedelta(seconds=1)).astimezone(zone).date()
	else:
		if not check_in or free_cancel_days is None:
			return None
		until = getdate(check_in) - timedelta(days=int(free_cancel_days))
	if booked and until < booked:
		return None
	return until


# --- on the Reservation ----------------------------------------------------------

def _property_tz(property: str) -> str:
	from frappe.utils import get_system_timezone
	return (frappe.db.get_value("Property", property, "timezone") or "").strip() \
		or get_system_timezone()


def _local_today(property: str) -> date:
	from kamra.no_show import property_now
	return property_now(property).date()


def _booked_on(doc) -> date:
	"""The local day the booking came in: today for a new one, the day of
	its creation (site clock -> the property's zone) for a modify, so a
	modify never moves a Hotel booking's charge date later."""
	if doc.is_new() or not doc.get("creation"):
		return _local_today(doc.property)
	from zoneinfo import ZoneInfo

	from frappe.utils import get_datetime, get_system_timezone
	created = get_datetime(doc.creation)
	try:
		created = created.replace(tzinfo=ZoneInfo(get_system_timezone())) \
			.astimezone(ZoneInfo(_property_tz(doc.property)))
	except Exception:
		pass
	return created.date()


def apply_to(doc, e: dict) -> None:
	"""R8: who collects, from when and the free-cancellation day, on a
	Reservation an alta or a modify from Channex is about to save (the
	caller saves). is_pay_at_hotel follows: 1 only when the hotel collects
	from the guest. Money already taken is not touched."""
	collector = collector_of(e.get("payment_collect"), e.get("payment_type"),
	                         e.get("channel") or doc.get("channel"))
	booked_on = _booked_on(doc)
	# a booking already here keeps the days it was sold on (kamra.sold_terms)
	sold = kept(doc)
	free_days = sold["free_cancel_days"] if sold else \
		frappe.db.get_value("Property", doc.property, "free_cancel_days")
	doc.ota_collect = collector
	doc.ota_charge_from = charge_from_of(collector, doc.check_in_date, booked_on)
	doc.ota_free_cancel_until = free_cancel_until_of(
		e.get("penalty_from"), doc.check_in_date,
		None if free_days is None else int(free_days), booked_on,
		_property_tz(doc.property))
	doc.is_pay_at_hotel = 1 if collector == HOTEL else 0
	# what the platform changes rings the bell (kamra.notifications), and the
	# address it gave this booking is this booking's (kamra.guest_email)
	doc.flags.kamra_from_channel = True
	if e.get("email") and doc.meta.has_field(GUEST_EMAIL_FIELD) and frappe.utils.validate_email_address(e["email"]):
		doc.set(GUEST_EMAIL_FIELD, e["email"].strip())
	if doc.meta.has_field(PENALTIES_FIELD):
		penalties = e.get("cancel_penalties")
		doc.set(PENALTIES_FIELD, json.dumps(penalties, sort_keys=True) if penalties else None)


_TO_COME = ("Confirmed", "Requested")
# what the desk took outside Kamra's bills (Caja Mayor) counts as paid of a stay in these (D-HR-172): to come, also one
# that waits for its payment (as the desk's are born, and as one whose deadline passed stays: HR-548), and in house.
# Counting it neither confirms it nor moves its deadline (HR-553f).
_OUTSIDE_COUNTS = (*_TO_COME, "Pending Payment", "Checked In")


def _due(status: str | None, money: dict) -> float:
	"""What is owed, or below 0 what the guest is owed. Before arrival the
	balance stops at 0 (api._stay_balances): a stay cut short after it was paid,
	or paid twice, says what is over here. A security deposit the hotel holds is
	not money to give back yet: it has its own refund. In a group whose bill pays
	its rooms, only what is over of all it costs (kamra.group_money)."""
	due = round(flt(money.get("due")), 2)
	if "over" in money:
		over = round(sum(x for _f, x in money["over"]), 2)
		return -over if over else max(0.0, due)
	if money.get("gone_back"):
		return -flt(money["gone_back"])  # of its credit, only what is its guest's
	if status in _TO_COME and money.get("source") == "ota" and due <= _CENT:
		return min(due, -flt(money.get("guest_back")))
	if status in _TO_COME and money.get("source") == "booking":
		due = round(flt(money.get("total")) - flt(money.get("paid")) - flt(money.get("covered"))
		            + flt(money.get("for_others")), 2)
	return min(0.0, round(due + flt(money.get("held")), 2)) if due < 0 else due


def _card_line_from_outside(reservation: str) -> bool:
	"""Whether the platform's virtual card of a stay was charged outside Kamra's bills (Caja Mayor, «Sí») and its check-out,
	once opened, already wrote it on its bill."""
	from kamra.reservation_state import paid_outside_bills_of

	got = paid_outside_bills_of([reservation]).get(reservation) or {}
	return got.get("card") is True and flt(got.get("settled")) > _CENT


def _with_held(money: dict) -> dict:
	"""{booking: api._stay_balances' row}, with what the hotel keeps of a credit
	for now (`held`): the security deposit, and, in a group whose rooms one of
	them paid, what the others still owe. In one whose bill pays them (or with a
	main room), what is to be given back and from which folio (`over`,
	kamra.group_money)."""
	if not money:
		return {}
	from kamra.group_money import in_the_end, main_gives_back
	held: dict = {}
	out: dict = {}
	groups: dict = {}
	# what the group's bill has over is in `over`, of the room it hangs from: not again in who settles it
	before = {n: _own_part(m) for n, m in money.items()}
	settles = {n for n, m in money.items() if flt(m.get("group_over")) > 0}
	money = _paid_outside(before)
	for r in frappe.get_all("Security Deposit", filters={
			"reservation": ("in", list(money)), "balance": (">", 0)}, fields=["reservation", "balance"]):
		held[r.reservation] = flt(r.balance)
	in_groups = frappe.get_all("Reservation", filters={
		"name": ("in", list(money)), "group_booking": ("is", "set")},
		fields=["name", "group_booking", "status", "amount_after_tax", "ota_collect"])
	# what the others owe, and what an ended room paid, read at once for every room, not one by one (HR-541)
	others = _others_owe_of({r.name: r.group_booking for r in in_groups})
	pays = _guest_payments_of([r.name for r in in_groups if r.status in ENDED] or [""])
	for r in in_groups:
		if r.group_booking not in groups:
			groups[r.group_booking] = in_the_end(r.group_booking)
		group = groups[r.group_booking]
		mine = [(f, x) for n, f, x in group.over() if n == r.name] if group else []
		if mine or (group and (r.name in group.covered or r.name == group.main_name)):
			if r.name not in group.covered and r.name != group.main_name:
				# on its own, and the group's bill hangs from it: what is over on its virtual card, too
				card, own = over_on_card(r, {**money[r.name], "held": held.get(r.name, 0.0)})
				mine += [(None, card or -own)] if card or own < -_CENT else []
			elif money[r.name].get("unknown"):
				# its bill could not be read now: its posted balance misses the nights to come, and is no money to give back
				# («Por cobrar» said 160 to give back of a stay that owes 40; 70B). Only what the group has over, above
				pass
			elif flt(money[r.name].get("outside_over")) > _CENT:
				# its virtual card charged in Caja Mayor («Sí») for its part whole, which the guest's money had paid: theirs
				# goes back to them, as the check-out gives it back (68-K1, L67-d3-1). The main room in house that is not the
				# group's to pay: all its bill has in its favour, also what the guest paid beyond it (the nights an early
				# departure took off, L68-d2-1), as the check-out gives it back from its bill, not kept for what the other rooms
				# owe (as the branch below, with its card on its bill: review 68, 🟡 1). With only what was over of the card's
				# part, the page said 20 to give back and the check-out 166,67 (68N-3)
				back = flt(money[r.name]["outside_over"])
				if r.name == group.main_name and r.name not in group.covered and r.status in (*_TO_COME, "Checked In"):
					# before arrival too, its balance before the stop at 0 (_unstopped): as once in house (L68b-d-3)
					back = max(back, round(-_unstopped(r, money[r.name]) - sum(x for _f, x in mine), 2))
				if r.name == group.main_name and group.payer and any(f is not group.payer for f in group.unpaid_fees()):
					# what the check-out pays with it of the fees nobody paid of the rooms that will not come is not given back
					# (group_money.Position.next_move: the main room's money pays them, once Caja's is on its bill): the page
					# said 20 to give back that the check-out took to the other room's fee (L68b-d-1). Only with what it has
					# beyond what the group still lacks: with another room to come unpaid, the page said 0 and it gave 120
					brings = flt(money[r.name].get("paid")) - flt(before[r.name].get("paid"))
					back = min(back, round(main_gives_back(r.group_booking, brings) - sum(
						x for f, x in mine if f == group.payer.name), 2))
				mine += [(None, back)] if back > _CENT else []
			elif r.name == group.main_name and r.name not in group.covered and r.status == "Checked In" and group.payer \
					and group.pays() and _card_line_from_outside(r.name) and card_due(r.name) <= _CENT \
					and group._card_back(r.name) <= _CENT:
				# its check-out was opened and wrote there the card charged outside («Sí»): what goes back is what the check-out
				# gives, worked out as it does and as before it was opened (main_gives_back, above). Off its bill as it is now,
				# with all the fees nobody paid taken off, the page said 60, or 0, where the sheet still gives back 70 (72A)
				back = main_gives_back(r.group_booking, 0.0)
				said = round(sum(x for f, x in mine if f == group.payer.name), 2)
				if back < said - _CENT:
					mine = [(f, x) for f, x in mine if f != group.payer.name] + ([(group.payer.name, back)] if back > _CENT else [])
				elif back > said + _CENT:
					mine += [(None, round(back - said, 2))]
			elif r.name == group.main_name and r.name not in group.covered and r.ota_collect == VIRTUAL_CARD \
					and r.status in (*_TO_COME, "Checked In") and not money[r.name].get("card_outside") \
					and -_unstopped(r, money[r.name]) > _CENT and card_due(r.name) <= _CENT:
				# the main room, its virtual card charged whole on its bill (the check-out posts the Caja line there, «Sí»):
				# its credit is the guest's own money beyond their part, which the check-out gives back from its bill, not
				# kept for what the other rooms owe (review 68, 🟡 1: 8-None, «devolver 0» on the page and 146,67 at the
				# check-out). As the room that is not the main one below (68J G3A). Also with what the group's position has
				# over for it already (`mine`: what its bill has left once it paid the others' stays), and before arrival
				# (_unstopped): with its card charged in Kamra («No») the page said 68 to give back and the check-out 398,
				# all its bill has in its favour (68N-7b). Less, as above, the fees of the rooms that will not come it pays.
				# Less only what is over on the room's own bill: what the group's bill has over is not in its balance (the
				# room's own, _own_part, 68N-8). Less that too, what the guest's money in Caja pays of their part at the
				# check-out, which then goes back with the rest of the card's, went untold: «Por cobrar» said 59,33 to give
				# back where the check-out gives 66,66 («No», resident, part paid; 68N-10c)
				fees = sum(f.balance for f in group.unpaid_fees() if f is not group.payer) if group.payer else 0.0
				bill = group.bill.name if group.bill else None
				# what the card was charged beyond its part, and is not in `mine` yet, goes back to the card and pays no fee, as
				# the check-out does (group_money.payer_has): with the fee of a room cancelled late, the page said 90 to give
				# back to the card and the check-out gave 100 (70B)
				card = max(0.0, group._card_back(r.name) - sum(x for f, x in mine if f != bill)) if fees else 0.0
				left = lambda took: round(took - min(max(0.0, took - card), fees), 2) if group.payer else took  # noqa: E731
				back = left(round(-_unstopped(r, money[r.name]) - sum(x for f, x in mine if f != bill), 2))
				# what the netted figure left out is not on the bill before the check-out: what may go back of it now (the
				# refunds of a room still to come, api._group_room_back) stays as it was
				late = round(max(0.0, back) - max(0.0, left(round(-_unstopped(r, money[r.name]) - sum(x for _f, x in mine),
				                                                   2))), 2)
				mine += [(None, back)] if back > _CENT else []
				if late > _CENT and back > _CENT:
					out[r.name] = {"at_check_out": late}
			if r.name == group.main_name and r.name not in group.covered and r.status in (*_TO_COME, "Checked In") \
					and not money[r.name].get("unknown"):
				# its virtual card charged beyond its part, and its guest owing of their own: all of that goes back to the card and
				# they pay theirs, as at the check-out (over_on_card), as said of a room that hangs the bill above. Netted, «Por
				# cobrar» gave 102,66 back to the card where the check-out gives 133,33, and the page took what the guest
				# owes from the group's 100 to give back (69A)
				card = over_on_card(r, {**money[r.name], "held": held.get(r.name, 0.0)})[0]
				if card > _CENT:
					bill = group.bill.name if group.bill else None
					mine = [(f, x) for f, x in mine if f and f == bill] + [(None, card)]
					# before arrival no more goes back of its bill than what is on it
					late = round(max(0.0, card - max(0.0, -_unstopped(r, before[r.name]))), 2)
					out[r.name] = {"at_check_out": late} if late > _CENT else {}
			if not mine and r.ota_collect == PLATFORM and flt(money[r.name].get("guest_back")) > _CENT:
				mine = [(None, flt(money[r.name]["guest_back"]))]  # the platform pays this room: no part of the group's money
			# a room that pays its own bill: what its check-out collects on it is told apart from what goes back (68N-10); so
			# is what the last room the group's bill pays has on its own (a minibar), when that bill has money over (69I)
			out[r.name] = {**out.get(r.name, {}), "over": mine,
			               **({"pays_own": True} if mine and (r.name not in group.covered or r.name in settles) else {})}
		elif group:
			continue
		elif r.status in (*_TO_COME, "Checked In"):
			# what its virtual card's charge in Caja Mayor («Sí») left over of the guest's own money goes back to them, as
			# the check-out gives it back: not kept for what the other rooms owe (68J G3A in a group, `outside_over`)
			# Once its card is charged whole, on its bill too (the check-out posts the Caja line there), its credit is the
			# guest's own money beyond their part, which the check-out gives back from its bill (D-HR-170, card_due)
			own, credit = flt(money[r.name].get("outside_over")), -flt(money[r.name].get("due"))
			if own <= _CENT and credit > _CENT and others[r.name] > _CENT and r.ota_collect == VIRTUAL_CARD \
					and r.status == "Checked In" and card_due(r.name) <= _CENT:
				own = credit
			own = max(own, flt(money[r.name].get("guest_back")))  # paid for a person of this room: never the others'
			free = max(0.0, credit - own) if own > _CENT else others[r.name]
			held[r.name] = held.get(r.name, 0.0) + min(others[r.name], free)
		elif r.status in ENDED:
			# cancelled itself: only what it paid beyond its own price was the others'
			paid = sum(flt(p.amount) for p in pays[r.name]
			           if flt(p.amount) > 0 and p.payment_kind != "Security Deposit")
			held[r.name] = held.get(r.name, 0.0) + min(
				max(0.0, paid - flt(r.amount_after_tax)), others[r.name])
	# and what the bill of one that left on its own has in its guest's favour since (110E)
	for n, x in gone_back([n for n, m in money.items() if flt(m.get("due")) < -_CENT and n not in out]).items():
		out[n] = {"gone_back": x}
	return {n: {**m, "held": held.get(n, 0.0), **out.get(n, {})} for n, m in money.items()}


def _gone_in_credit(where: str, values: dict) -> list:
	"""The stays that left, of no group, whose open bills are in credit: a charge was voided, lowered or discounted after."""
	return frappe.db.sql(
		"""SELECT r.name, -SUM(f.balance) AS credit, r.actual_check_out, r.ota_collect
		   FROM `tabFolio` f JOIN `tabReservation` r ON r.name = f.reservation
		   WHERE """ + where + """ AND f.folio_type IN ('Guest', 'Extra') AND f.status != 'Closed' AND f.balance != 0
		     AND r.status = 'Checked Out' AND IFNULL(r.group_booking, '') = ''
		   GROUP BY r.name HAVING credit > %(cent)s""", {**values, "cent": _CENT}, as_dict=True)


def gone_back(names: list) -> dict[str, float]:
	"""{stay: what goes back to its guest} of those of `names` that left on their own and whose bill is in their favour since
	(110E): never more than what they paid here over what they owe here. What a platform took, or its virtual card was charged
	over, is not theirs; nor what a movement outside Kamra's bills settled beyond the money it brought, nor what is within
	the change of a payment in another currency. One with its virtual card still to charge, or a card payment the desk is
	asked about, says it its own way (left_uncharged, card_asks). Nothing more is read when none of them is in credit."""
	if not names or not (rows := _gone_in_credit("f.reservation IN %(names)s", {"names": tuple(names)})):
		return {}
	from kamra.reservation_state import paid_outside_bills_of

	names = tuple(r.name for r in rows)
	outside = paid_outside_bills_of(list(names))
	off = dict(frappe.db.sql(  # taken off after it left: what it owed then, its bill already had
		"""SELECT r.name, -SUM(c.total) FROM `tabFolio Charge` c JOIN `tabFolio` f ON f.name = c.parent
		   JOIN `tabReservation` r ON r.name = f.reservation
		   WHERE r.name IN %s AND f.folio_type = 'Guest' AND c.charge_type = 'Allowance' AND c.creation > r.actual_check_out
		   GROUP BY r.name""", (names,)))
	foreign = set(frappe.db.sql_list(
		"""SELECT f.reservation FROM `tabFolio Payment` p JOIN `tabFolio` f ON f.name = p.parent
		   JOIN `tabProperty` y ON y.name = f.property
		   WHERE p.parenttype = 'Folio' AND f.reservation IN %s AND IFNULL(p.currency, '') NOT IN ('', y.currency)""", (names,)))
	out = {}
	for r in rows:
		res = _reservation(r.name)
		if left_uncharged(res) or card_asks(res):
			continue
		if r.ota_collect in PAID_TO_PLATFORM:
			card = _card_charged(res) if r.ota_collect == VIRTUAL_CARD else 0.0
			theirs = _paid_here(res) - card - max(0.0, _owed_here(res) - flt(off.get(r.name)))
		else:
			theirs = _paid_here(res)
		back, there = min(flt(r.credit), theirs), outside.get(r.name) or {}
		slack = flt(there.get("written_slack"))
		if there.get("written_amount") is not None:
			short = flt(there.get("settled")) - flt(there["written_amount"])
			back -= short if short > max(slack, _CHANGE) else 0.0
		if back > (_CHANGE if slack or r.name in foreign else _CENT):
			out[r.name] = round(back, 2)
	return out


def _own_part(m: dict) -> dict:
	"""An _stay_balances row (`m`) without what the group's bill has over that hangs on it (`group_over`, of the last
	room in): that is the group's money, which the check-out gives back from that bill, not what this room owes or has
	in its favour. Read so, the money its guest paid in Caja Mayor pays their own part as at the check-out, on the screens
	(paid_outside_shown) as on the page (_with_held): with the group's over netted, «Pago» counted the 20 of the
	resident's tax paid there before arrival and not once in house (review 68u, 🟠 1). `over_apart` says how much was
	left out, for _outside_in_groups."""
	over = flt(m.get("group_over"))
	if over <= 0:
		return m
	return {**{k: v for k, v in m.items() if k != "group_over"}, "due": round(flt(m.get("due")) + over, 2),
	        "over_apart": over}


def _paid_outside(money: dict, shown: bool = False, here: bool = False) -> dict:
	"""`money` (_with_held's) with what the desk took outside Kamra's bills (reservation_state.paid_outside_bills_of)
	counted as paid, as the stay's check-out will count it (D-HR-172), in every state the screens show it owing:
	to come and in house. On its own, it pays all its bill owes, whatever its amount (D-HR-153); in a group, up to
	its amount, for its room and then the others (D-HR-165/167, `_outside_in_groups`). Of a stay its platform's
	virtual card pays, money of the guest's own (`card` False) never pays nor marks the card: the card is charged
	whole and what the guest paid beyond their own part goes back after (`caja_guest`, collection; D-HR-170); its
	card, once the desk said it was (`card`), pays it (`card_outside`). Read at once for every stay, not one by one.
	`shown` (paid_outside_shown): `money` is api._stay_balances' own, a stay its platform's virtual card pays is left
	as it is unless its card was charged there (`card` True: paid, as the notice says) or its guest's own money pays their
	part (`card` False: before the card is charged, only what is not the card's, so the page tells the notice's figure,
	HR-553m), and what it paid so is said (`outside`: {amount, by}, and `card` True when it was the card), with what of it
	goes back to the card (`card_back`, the check-out's figure), also once it pays nothing more (`amount` 0, 68N-5).
	And what its group's bill lacks (`group_owes`; `group_left` of the last one in) is what is left of it after that
	money, shown or not (_group_left, 69F). Not `shown`, what a loose movement leaves over in Caja is `outside_left` {amount, by}, for
	the list of what is to give back (_lines_of, 73C). So is what a group's rooms leave over there, told on the one that
	leaves last, whose check-out says it (_tell_groups_over, D-HR-184, 74A), or, with `here`, on the one asked for."""
	from kamra.reservation_state import paid_outside_bills_of

	if not money:
		return money
	rows = {r.name: r for r in frappe.get_all("Reservation", filters={"name": ("in", list(money))},
	                                          fields=["name", "status", "ota_collect", "group_booking", "property",
	                                                  "booked_check_out_date", "check_out_date"])}
	groups = {r.group_booking for r in rows.values() if r.group_booking}
	mates = {r.name: r for r in frappe.get_all("Reservation", filters={"group_booking": ("in", list(groups))},
	                                           fields=["name", "status", "ota_collect", "group_booking",
	                                                   "booked_check_out_date", "check_out_date"])} if groups else {}
	got = paid_outside_bills_of([*rows, *(n for n in mates if n not in rows)])
	fees = _fees_of_the_last(money, {**mates, **rows})
	if not got:
		return {**money, **{n: _asked_there(money[n], x) for n, x in fees.items()}} if fees else money
	money = dict(money)
	live = _OUTSIDE_COUNTS
	every = {**mates, **rows}
	spare: dict = {}
	over_there: dict = {}
	short: dict = {}
	late: dict = {}
	taken = _outside_in_groups(money, every, got, live, spare, leaves=over_there, asks=short, by_last=fees, late=late)
	# what its group's money paid of others that left and is no longer there: asked on this one (77B). It is no less paid by
	# its guest, but part of the others' («for the rest of the group»): taken off `paid`, the page said −100 paid (78C)
	for n, x in short.items():
		if n in rows and x["amount"] > _CENT:
			if back := flt(money[n].get("guest_back")):  # what they paid of it here does not go back to them: paid by a link, the page of one
				# the platform collects itself asked those 250 again (106D)
				money[n] = {**money[n], "guest_back": round(max(0.0, back - x["amount"]), 2)}
			money[n] = {**money[n], "due": round(flt(money[n].get("due")) + x["amount"], 2),
			            "for_others": round(flt(money[n].get("for_others")) + x["amount"], 2), **({} if shown else {"outside_asks": x["amount"]})}
	for o in got.values():  # and once its check-out was opened, the same, on its bill already
		for n, x in (o.get("asked_at") or {}).items():
			if n in rows:
				money[n] = {**money[n], "paid": round(flt(money[n].get("paid")) + x, 2),
				            "for_others": round(flt(money[n].get("for_others")) + x, 2)}
	if spare:
		money.update({n: _group_left(m, *spare[rows[n].group_booking]) for n, m in money.items()
		              if n in rows and rows[n].group_booking in spare})
	# where a group's money was recorded, for a room its mate's movement pays
	where = {every[k].group_booking: x.get("by") for k, x in got.items() if k in every and every[k].group_booking}
	for n, r in rows.items():
		m, o = money[n], got.get(n)
		if (pays := late.get(n)) and not (o and o.get("card") is False):  # it left, and its group's money pays what it owes, or part of it (110B)
			by = (o or {}).get("by") or where.get(r.group_booking)
			money[n] = {**m, "due": round(flt(m.get("due")) - pays, 2), "paid": round(flt(m.get("paid")) + pays, 2),
			            **({"outside": {"amount": pays, "by": by}} if shown else {})}
			continue
		theirs = r.ota_collect == VIRTUAL_CARD and o and o.get("card") is False \
			and r.status in (*live, *ENDED, "Checked Out") and o.get("amount") is not None
		if r.ota_collect == VIRTUAL_CARD and not o and taken.get(n, 0.0) > _CENT and card_due(n) > _CENT:
			# its card still to be charged, and its mates' money pays its guest's part: as their own would (104A)
			theirs, o = True, {"amount": taken[n], "by": where.get(r.group_booking)}
		if shown and r.ota_collect == VIRTUAL_CARD and not (o and o.get("card") is True) and not theirs and (o or n not in taken):
			continue  # the card first, whole (D-HR-169/170): what goes back after is the collection notice's
		if theirs:
			left = max(0.0, flt(o.get("amount")))  # what it paid beyond what it settled on the bills
			if r.group_booking and n in taken:  # in a group, only their own part: the rest is the group's (HR-553m)
				left = taken[n]
			if (card := card_due(n)) > _CENT:  # gone too, its card said not to go through (HR-557b): still the card's, whole
				if shown:  # the page's figure is the notice's: the card whole and what their money lacks of the rest (HR-553m)
					take = min(left, max(0.0, flt(m.get("due")) - card))
					if take > _CENT:
						money[n] = {**m, "due": round(flt(m.get("due")) - take, 2),
						            "paid": round(flt(m.get("paid")) + take, 2),
						            "outside": {"amount": round(take, 2), "by": o.get("by"), **_written(o, take)}}
					continue
				# the card first, whole: this goes back after (D-HR-170), but its mates', which is only what it pays
				money[n] = {**m, "caja_guest": left}
				continue
			# the card was charged: this money pays what the guest still owes of their own, and the rest goes back
			# to them until the desk records it was given back (HR-553b: nothing else here remembers it). What was charged
			# to the card beyond what it pays for now is the card's (over_on_card): it pays nothing of theirs, nor is it
			# what they are owed. Netted against it, the page asked them their own again and their money all went back (67E)
			take = min(left, max(0.0, over_on_card(r, _own_part(m))[1]))
			back = round(left - take, 2)
			due = round(flt(m.get("due")) - take, 2)
			if r.status in _TO_COME:  # before arrival the balance stops at 0 (_stay_balances): what is the card's is not
				due = max(min(0.0, flt(m.get("due"))), due)  # told there either, as with all of it paid in Kamra
			money[n] = {**m, "due": due, "paid": round(flt(m.get("paid")) + take, 2),
			            **({"outside_back": _outside_back(r.property, back, o)} if back > _CENT else {}),
			            **({"outside": {"amount": round(take, 2), "by": o.get("by"), **_written(o, take)}}
			               if shown and take > _CENT else {})}
			continue
		if r.ota_collect == VIRTUAL_CARD and o and o.get("card") is False:
			continue  # the guest's own money with no exchange rate yet (`amount` None): it counts for nothing till then
		if r.ota_collect == VIRTUAL_CARD and o and o.get("card") is None:
			if o.get("ask"):  # asked on the booking's page, as a card payment without the card's mark (collection)
				money[n] = {**m, "outside_ask": o["ask"]}
			continue  # whose it was is asked first: nothing counts till then (D-HR-169)
		# its card charged there («Sí»): the card's part, whole, also once the guest's own money paid all the bill owes
		its_card = r.ota_collect == VIRTUAL_CARD and bool(o) and o.get("card") is True
		# a loose movement, no group nor virtual card, with what the stay owed when its amount was set (68J): it settles
		# that and no more (`upto`: what the bill went up by since is asked), and what its money still covers beyond what
		# the bill owes is left in Caja (`keeps`), as the check-out says it (saldo._loose_over), once nothing is owed
		loose = bool(o) and bool(o.get("whole")) and not r.group_booking and r.ota_collect != VIRTUAL_CARD \
			and o.get("upto") is not None
		left = _loose_left_in_caja(m, o, r.status in ENDED) if loose and r.status in (*live, *ENDED) else 0.0
		again = _given_there(r.property, left, o) if left and r.status in ENDED else {}  # the desk marks it once given back (74A)
		if its_card and r.status in ENDED:  # what its card brought there beyond the fee goes back to the card (74A)
			if back := _card_back_said(o, n):
				money[n] = {**m, **({"outside": {"amount": 0.0, "by": o.get("by"), **_written(o, 0.0), "card": True, "card_back": back,
				                                 "card_movement": o.get("movement"), **_card_back_text(r.property, back, o)}} if shown
				                    else {"outside_left": {"amount": back, "by": o.get("by"), "card": True}})}
			continue
		# one of a group cancelled, or that did not come: its fee, as far as what its mates left over covers it (76B)
		if fees.get(n):  # and as far as its group's last one in is asked it (78C)
			m = money[n] = _asked_there(m, fees[n])
		if r.status in ENDED and r.group_booking and (pays := min(taken.get(n, 0.0), max(0.0, flt(m.get("due"))))) > _CENT:
			by = [x["by"] for k, x in got.items() if k in every and every[k].group_booking == r.group_booking and x.get("by")]
			money[n] = {**m, "due": round(flt(m["due"]) - pays, 2), "paid": round(flt(m.get("paid")) + pays, 2),
			            **({"outside": {"amount": pays, "by": by[0] if len(by) == 1 else by[0].rsplit(" ", 1)[0]}} if shown and by else {})}
			continue
		# one cancelled, or that did not come: what the hotel keeps is settled already, and the rest still goes back (73D)
		if (r.status not in live and not left) or (flt(m.get("due")) <= _CENT and not its_card and not left):
			continue
		if r.group_booking:
			take = taken.get(n, 0.0)
		elif o and o.get("whole"):
			take = max(0.0, flt(m["due"]))
			if r.ota_collect == VIRTUAL_CARD:  # its card, charged there (`card` True): all its card pays and the stay's
				# own, never what the desk typed (extras), which the guest still owes (D-HR-170; HR-553g, as the check-out),
				# less what the guest paid of it already (`guest_paid`, HR-553k): else the guest was asked their tax twice.
				# The card's part whole, beyond what the bill owes: what the guest paid over their own (the stay cut short)
				# goes back to them, as the check-out says (saldo._settle_own, 67F). Topped at the bill, the page said Caja
				# paid less than the card's part and nothing went back (68-K1, L67-d3-1)
				# Before arrival the balance stops at 0 (_stay_balances): what the guest paid beyond the total (the nights new
				# dates took off) is read from it, or it was counted as what the movement settles (L68b-d-3: 462 of 200)
				take = max(card_due(n), round(_unstopped(r, m) - _typed_left(r, o), 2))
			elif loose:  # what the stay owed when its amount was set, less what it settled: not what was added since
				take = min(take, max(0.0, flt(o["upto"])))
		else:
			continue
		if r.status not in live:
			take = 0.0  # settled when it ended (_loose_left_in_caja counts what its bill still owes)
		if left and take <= _CENT:  # all of it paid in Kamra: only what is left in Caja is told
			money[n] = {**m, **({"outside": {"amount": 0.0, "by": o.get("by"), "over": {"amount": left, **again}}} if shown
			                    else {"outside_left": {"amount": left, "by": o.get("by")}})}
			continue
		# what the movement brought beyond the card's part: back to that card, the check-out's figure (`card_unspent`: what
		# it brought less what it settled charged to the card; less what the card still pays). Once the check-out was
		# opened it settles nothing more here, and the page still says it, as the check-out does (68N-5): it went quiet
		back = _card_back_said(o, n) if its_card and shown else 0.0
		if back and take <= _CENT:
			money[n] = {**m, "outside": {"amount": 0.0, "by": o.get("by"), **_written(o, 0.0), "card": True,
			                             "card_back": back, **_card_back_text(r.property, back, o)}}
			continue
		if take > _CENT:
			due = round(flt(m["due"]) - take, 2)
			if its_card and r.status in _TO_COME and m.get("source") == "booking":  # before arrival the balance stops at 0
				# (_stay_balances): what goes back is told by `paid` against the total (collection's `_due`)
				due = max(min(0.0, flt(m.get("due"))), due)
			# and what of it the guest's own money already paid (the card's part whole beyond what the bill owed): theirs,
			# to go back to them, which a group's bill (_with_held, `over`) does not see, as it is not on Kamra's bills
			over = round(max(0.0, take - max(0.0, flt(m["due"]))), 2) if its_card else 0.0
			if over > _CENT and flt(m.get("bill_lacks")) > 0:
				# the main room of a group whose bill is open: what that leaves over pays first what the bill lacks, as its
				# check-out does once it writes Caja's line (group_money.next_move); its page said 171,60 to give back and the
				# check-out gave nothing (69A)
				pays = min(over, m["bill_lacks"])
				m = {**m, "for_others": round(flt(m.get("for_others")) + pays, 2)}
				over = round(over - pays, 2)
				due = min(0.0, round(due + pays, 2)) if due < 0 else due
			money[n] = {**m, "due": due, "paid": round(flt(m.get("paid")) + take, 2),
			            **({"card_outside": True} if its_card else {}),
			            **({"outside_over": over} if over > _CENT else {}),
			            **({"outside": {"amount": round(take, 2), "by": (o or {}).get("by") or where.get(r.group_booking),
			                            **_written(o, take),
			                            **({"card": True} if its_card else {}),
			                            **({"card_back": back, **_card_back_text(r.property, back, o)} if back else {}),
			                            **({"over": {"amount": left}} if left else {})}}
			               if shown else {"outside_left": {"amount": left, "by": o.get("by")}} if left else {})}
	return _tell_groups_over(money, rows, every, got, over_there, shown, here)


def _tell_groups_over(money: dict, rows: dict, every: dict, got: dict, over: dict, shown: bool, here: bool) -> dict:
	"""`money` with what each group's rooms left in Caja Mayor beyond what they all cost (74A). While one of them is to come or
	in, `over` ({group: (amount, by, {room: of its movement})}, _outside_in_groups), on the room that leaves last (the main one, of several): its
	check-out says it and gives it back (D-HR-184); with `here`, on the one asked for. Once all ended, what its app says is
	left of each movement and on which room (`ended`), to be marked as given back there."""
	from kamra.group_money import LIVE

	told: dict = {}
	for group, (left, by, at) in over.items():
		stays = [r for r in every.values() if r.group_booking == group and r.status in LIVE]
		if not stays:
			continue
		if here:
			told.update({n: {"amount": left, "by": by} for n, r in rows.items() if r.group_booking == group})
			continue
		stays = _leave_last(stays)
		main = frappe.db.get_value("Group Booking", group, "master_reservation") if len(stays) > 1 else None
		# with money of the guest's own beside a virtual card already charged, the movements it is in: the desk marks it there
		# once given back (97D, 97E)
		mark = shown and all(every[n].ota_collect != VIRTUAL_CARD or card_due(n) <= _CENT for n in at) and any(
			o.get("card") is False and n in every and every[n].group_booking == group and card_due(n) <= _CENT for n, o in got.items())
		told[main if main in stays else stays[-1]] = {"amount": left, "by": by, **({
			"movement": got[next(iter(at))]["record"], "each": {got[n]["record"]: x for n, x in at.items()}} if mark and at else {})}
	for o in got.values():
		if (x := o.get("ended")) and x["on"] in rows:
			was = told.get(x["on"])
			told[x["on"]] = {"amount": x["amount"], "by": x["by"], "text": x["text"], "movement": x["movement"]} if not was else {
				**was, "amount": round(was["amount"] + x["amount"], 2), "by": was["by"].rsplit(" ", 1)[0], "text": None}
	for n, x in told.items():
		if n not in rows:
			continue
		m = money[n]
		money[n] = {**m, "outside": {"amount": 0.0, "by": x["by"], **(m.get("outside") or {}), "over": x}} if shown \
			else {**m, "outside_left": {"amount": x["amount"], "by": x["by"]}}
	return money


def asked_on_bill(res) -> float:
	"""What the bill of a group's room holds of the others', written there when its check-out was opened: what the group's money
	outside Kamra's bills paid of them and no longer has (`asked_at`, _paid_outside). It is not money its guest paid (78C)."""
	from kamra.reservation_state import paid_outside_bills_of

	if not res.get("group_booking"):
		return 0.0
	rooms = frappe.get_all("Reservation", filters={"group_booking": res.group_booking}, pluck="name")
	return round(sum(flt((o.get("asked_at") or {}).get(res.name)) for o in paid_outside_bills_of(rooms).values()), 2)


def _fees_apart(position, said: float) -> float:
	"""Of the fees nobody paid of a group's rooms that will not come (`position`, group_money.in_the_end), what is not in
	what its rooms are asked for its bill (`said`) already: to come, none is; in house, or in the last one's own figures, all."""
	fees = sum(f.balance for f in position.unpaid_fees())
	return max(0.0, round(fees - max(0.0, said - max(0.0, position.needs())), 2))


def _in_what_is_asked(position, said: float, paid: dict) -> dict:
	"""{room that will not come: what of its fee is in what the last one in is asked (`said`) already}: its check-out takes them
	with the group's bill. Less what their mates' money pays of each (`paid`)."""
	last, out = sum(f.balance for f in position.unpaid_fees()) - _fees_apart(position, said), {}
	for f in position.unpaid_fees() if last > _CENT else ():
		out[f.reservation] = x = round(min(last, max(0.0, f.balance - paid.get(f.reservation, 0.0))), 2)
		last -= x
	return out


def _fees_of_the_last(money: dict, rooms: dict) -> dict:
	"""_in_what_is_asked, of every group: the last one in was asked the 700 of its group and the cancelled one its 100 of them
	again (78D), also with a room its platform's virtual card pays beside them (97A). Of a group with money outside Kamra's
	bills, _outside_in_groups says it after, less what that money pays."""
	from kamra.api import _stay_balances
	from kamra.group_money import in_the_end

	owes = {rooms[n].group_booking for n, m in money.items() if n in rooms and rooms[n].status in ENDED and flt(m.get("due")) > _CENT}
	inside = {r.name: r.group_booking for r in rooms.values() if r.group_booking in owes - {None, ""} and r.status == "Checked In"}
	rows = {**(_stay_balances(more) if (more := [n for n in inside if n not in money]) else {}), **{n: money[n] for n in inside if n in money}}
	said: dict = {}
	for n, m in rows.items():
		said[inside[n]] = said.get(inside[n], 0.0) + max(0.0, flt(m.get("group_share"))) + max(0.0, flt(m.get("group_part")))
	out: dict = {}
	for g, asked in said.items():
		if asked > _CENT and (position := in_the_end(g)):
			out.update({n: x for n, x in _in_what_is_asked(position, asked, {}).items() if n in money})
	return out


def _asked_there(m: dict, fee: float) -> dict:
	"""`m`, of a room that will not come, without what of its fee the last one in is asked: its group owes it (78C)."""
	x = min(fee, max(0.0, flt(m.get("due"))))
	return {**m, "due": round(flt(m["due"]) - x, 2), "group_owes": round(flt(m.get("group_owes")) + x, 2)} if x > 0 else m


def _leave_last(stays: list) -> list:
	"""The names of the ones of these that leave last, in order."""
	last = max(str(r.check_out_date) for r in stays)
	return sorted(r.name for r in stays if str(r.check_out_date) == last)


def _given_there(prop: str, left: float, o: dict) -> dict:
	"""Of what is left in Caja Mayor of a loose stay that ended, its text in the currency it was paid in and the app's record
	of it (`movement`), which the desk marks once it is given back (as _outside_back)."""
	back = _outside_back(prop, left, o)
	return {"text": back["text"], "movement": back["movement"]} if back["movement"] else {}


def _card_back_said(o: dict, name: str) -> float:
	"""Of a stay whose platform's virtual card was charged outside Kamra's bills (`card` True), what of that money goes back
	to the card, as its check-out says it: what it brought less what it settled charged to the card (`card_unspent`, of
	the app, hooks.py) and less what the card still pays (card_due), said beyond `card_slack` (rounding, the exchange
	rate); 0 without it (no exchange rate kept). The same before the check-out is opened, when nothing is charged to the
	card yet, and after, when it was (68N-5): the page said it only while the movement still settled something, and of a
	group's room only (its `amount`, less what it settled of the guest's tax too: not the check-out's figure)."""
	if o.get("card_unspent") is None:
		return 0.0
	back = round(flt(o["card_unspent"]) - card_due(name), 2)
	return back if back > max(_CENT, flt(o.get("card_slack"))) else 0.0


def _card_back_text(prop: str, back: float, o: dict) -> dict:
	"""What goes back to the card (`back`, _card_back_said, in the property's currency) written in the currency the card
	was charged in when that is not the property's (`card_text`; the app's `card_currency`, `card_symbol` and `card_per`,
	hooks.py), as its check-out writes it: the page said it in the property's, the check-out in the movement's, the same
	money in two currencies (review 68d). Nothing in the property's own: the page writes it as all its figures."""
	if not o.get("card_per") or not o.get("card_currency"):
		return {}
	return {"card_text": _outside_back(prop, back, {"per": o["card_per"], "currency": o["card_currency"],
	                                                "symbol": o.get("card_symbol")})["text"]}


def _written(o: dict | None, take: float) -> dict:
	"""Of the stay's own movement outside Kamra's bills (`o`, reservation_state.paid_outside_bills_of), what the page's
	line says of it: its amount as the desk wrote it (`written`, «US$200.00»), not what it settles now (`take`), and,
	apart, what it settles beyond that amount (`beyond`: what it settled on the bills already and settles now, less its
	amount in the property's currency), said only beyond a cent (and the exchange's `written_slack`): the tax of what
	the platform sold its virtual card's «Sí» pays (`card`, D-HR-181), or the whole stay a loose movement pays whatever
	its amount (D-HR-153). Three figures for one movement, before (L68-d-1). Nothing without `written` (a room its
	group's mate's movement pays, an app that does not say it), nor `beyond` without its amount known here."""
	if not o or not o.get("written"):
		return {}
	out = {"written": o["written"]}
	if o.get("written_amount") is not None:
		beyond = round(flt(o.get("settled")) + take - flt(o["written_amount"]), 2)
		if beyond > max(_CENT, flt(o.get("written_slack"))):
			out["beyond"] = {"amount": beyond, **({"card": True} if o.get("card") is True else {})}
	return out


def _loose_left_in_caja(m: dict, o: dict, ended: bool = False) -> float:
	"""Of a loose movement with what the stay owed when its amount was set (`upto`, 68J), what is left in Caja Mayor
	once it settles what the bill owes: what its money still covers (`keeps`, the least of that figure and its amount,
	less what it settled) less what the bill owes, said only beyond `keeps_slack` (rounding, the exchange rate) and
	only once the bill owes nothing more (what the bill owes is within `upto`): the check-out's rule (saldo._loose_over).
	0 without `keeps` (its exchange rate not kept, a movement from before): then nothing is said, as before. Of one
	`ended`, all that came in less what the hotel keeps and what was given back already (`keeps`), whatever it owed (74A)."""
	if o.get("keeps") is None:
		return 0.0
	owes = max(0.0, flt(m.get("due")))
	if not ended and owes > flt(o["upto"]) + _CENT:
		return 0.0  # the bill went up beyond it: that is asked, and nothing is left
	left = round(flt(o["keeps"]) - owes, 2)
	return left if left > max(_CENT, flt(o.get("keeps_slack"))) else 0.0


def _unstopped(res, m: dict) -> float:
	"""`due` of an _stay_balances row (`m`) of a stay as it is before arrival without its stop at 0: below 0, what was
	paid beyond the total, as collection's `_due` reads it (`source` booking) and as its bill says it once in house. Of
	any other, `due` as it is (L68b-d-3)."""
	if res.status in _TO_COME and m.get("source") == "booking":
		return round(flt(m.get("total")) - flt(m.get("paid")) - flt(m.get("covered")) + flt(m.get("for_others")), 2)
	return flt(m.get("due"))


def _typed_left(res, got: dict) -> float:
	"""What the desk typed on a stay's bills (_billed: extras) and what the hotel sold of it beyond the platform's sale
	(hotel_sales_due: the nights it added, D-HR-181, and what it charges apart, review 68) that its guest has still to pay, when its virtual card was charged outside Kamra's
	bills (`card` True): less what they paid on those bills of their own (`guest_paid`), which pays that first. The rest
	of the stay is the movement's, as the check-out settles it (HR-553k). Below 0, what they paid beyond it, however it
	came to be beyond (the nights the hotel added that an early departure or new dates took off, their tax paid in Kamra
	before the movement): it goes back to them whole, and pays no part of the stay: the movement pays the card and the
	tax the guest's document put on what the platform sold, always (D-HR-181, question 4). Floored at 0, the movement
	paid the card alone once the bill was in their favour and that tax came off what went back (L68-d2-1); floored at
	what an early departure took off (68N), new dates gave back 200 of 220 and their tax paid before the movement was
	kept or given back as the stay went (review 68b, 🔴 1 and 🟠 2; 68N-3)."""
	return round(_billed(res)[1] + hotel_sales_due(res) - flt(got.get("guest_paid")), 2)


def paid_outside_shown(money: dict, here: bool = False) -> dict:
	"""{booking: api._stay_balances' row} as a screen shows it, or a message tells it, before the stay leaves: what
	the desk took for it outside Kamra's bills (Caja Mayor) counted as paid, with the figure «Por cobrar», the collection
	notice and the check-out give (_paid_outside, D-HR-172), and `outside` {amount, by}, what of `paid` it is and where it
	was recorded. A stay its platform's virtual card pays stays as it is (D-HR-169/170), unless the desk said the movement
	was that card (`card` True: it paid it, `card_outside`, as «Por cobrar» says). Nothing is charged nor settled
	here: the check-out settles it (the app that records it). Read at once for every stay, not one by one. Of the last
	room of a group whose bill has money over, its own (_own_part): the check-out collects that on the room's bill and
	gives the group's back from the group's. Netted, the page said 0 and «Hoy» −56 where it collects 44 and gives
	back 100 (L68c-d-1, 68N-10). Only while the room has something of its own left to collect: with nothing, its
	check-out only gives back, what is over on the room and the group's, and its row says both, as it did before. Of
	its own only, «Hoy» lost what goes back from the group's bill (531,33 → 471,33, review 68N-10, 🟠 1; 68N-10b).
	Something of its own is what its guest owes once what is over on the platform's virtual card is out (over_on_card),
	as its check-out collects it: with the raw balance, a stay cut short before arrival with its cleaning unpaid read
	below 0 and «Hoy» gave back where the check-out collects 30,67 (review 68u2, 🟠 1; 68N-10c). Only the last room in of
	a group whose bill has money over: one query for those, none for any other. `here`: what a group has over in Caja
	Mayor is told on these rooms, not on the one that leaves last (_tell_groups_over: a new price's box)."""
	if not money:
		return money
	shown = _paid_outside({n: _own_part(m) for n, m in money.items()}, shown=True, here=here)
	if last := [n for n, m in money.items() if flt(m.get("group_over")) > 0]:
		rows = {r.name: r for r in frappe.get_all("Reservation", filters={"name": ("in", last)},
		                                          fields=["name", "status", "ota_collect"])}
		for n in last:
			owes = over_on_card(rows[n], shown[n])[1] if n in rows else flt(shown[n].get("due"))
			if owes <= _CENT:
				over = flt(money[n]["group_over"])
				shown[n] = {**shown[n], "group_over": money[n]["group_over"], "due": round(flt(shown[n].get("due")) - over, 2)}
	return _party_back_apart(shown)


def with_left_in_caja(money: dict) -> dict:
	"""`money` (paid_outside_shown's) with, in `due`, below 0, what is left in Caja Mayor beyond what a stay to come or
	in house owes (`outside`, `over`): what its page, the list of what is to give back and its check-out say (73C). A room that
	still owes something of its own says that: what its group has over is on its page and on the list (74A)."""
	return {n: {**m, "due": round(min(0.0, flt(m.get("due"))) - over, 2)} if (over := flt(
		((m.get("outside") or {}).get("over") or {}).get("amount"))) > _CENT and flt(m.get("due")) <= _CENT else m
		for n, m in money.items()}


def paid_outside_now(res, said: bool = False) -> dict | None:
	"""{amount, by, left} of a stay to come or in house: what the desk took outside Kamra's bills pays of it now
	(paid_outside_shown) and what it still owes; None when nothing does. One query for one with none. Of a stay its
	platform's virtual card pays, only its card charged there (`card` True, with `card` True here): the guest's own money
	goes back after the card is charged (D-HR-169/170). With `said`, also the line the page still says once it pays
	nothing more (`said` True, `amount` 0: the card charged there, its check-out opened, 68N-5): «Pago» says it as the
	page does, and counts nothing of it (review 68d). Of a group's room cancelled or that did not come, what of its fee
	its mates' money covers, so a link does not ask it again (76B)."""
	from kamra.reservation_state import paid_outside_bills_of

	fee = res.get("status") in ENDED and res.get("group_booking") and res.get("ota_collect") != VIRTUAL_CARD
	left = res.get("status") == "Checked Out" and res.get("group_booking")  # and of one that left, what its group's money pays (110B)
	if res.get("status") not in _OUTSIDE_COUNTS and not fee and not left:
		return None
	names = [res.name, *(frappe.get_all("Reservation", filters={"group_booking": res.group_booking}, pluck="name")
	                     if res.get("group_booking") else ())]
	got = paid_outside_bills_of(names)
	if not got or (res.get("ota_collect") == VIRTUAL_CARD and (got[res.name].get("card") is not True if res.name in got
	                                                          else card_due(res.name) > _CENT)):  # its mates' (guest_part, 104A)
		return None
	from kamra.api import _stay_balance

	money = _stay_balance(res.name)
	if money.get("unknown"):
		return None
	m = paid_outside_shown({res.name: money})[res.name]
	o = m.get("outside")
	if (fee or left) and flt((o or {}).get("amount")) <= _CENT:
		return None
	if not o or (flt(o.get("amount")) <= _CENT and not o.get("over")):
		# it pays nothing now: only the page says it, its line and what goes back to the card (_card_back_said, 68N-5)
		return {**o, "amount": 0.0, "said": True, "left": round(max(0.0, flt(m.get("due"))), 2)} if said and o else None
	return {**o, "left": round(max(0.0, flt(m.get("due"))), 2)}


def card_paid_outside(res) -> bool:
	"""Whether the desk charged the platform's virtual card of a stay to come or in house outside Kamra's bills
	(Caja Mayor, its movement said to be that card: `card` True of paid_outside_now). Then the card is neither offered
	nor charged again before check-out, which settles it (HR-553e, D-HR-172): what card_due still says is that."""
	return res.get("ota_collect") == VIRTUAL_CARD and bool((paid_outside_now(res) or {}).get("card"))


def _outside_back(prop: str, amount: float, got: dict) -> dict:
	"""What goes back to the guest of a stay its platform's virtual card paid, of their own money outside Kamra's
	bills (reservation_state.paid_outside_bills_of, `card` False): `amount` in the property's currency, `text` in the
	currency they paid it in, `by` where it was recorded and `movement`, the app's record of it, whose `given_back`
	the desk marks once it is given back (HR-553b)."""
	from kamra.localization import money_text

	text = money_text(prop, round(amount * (flt(got.get("per")) or 1.0), 2))
	own = (frappe.get_cached_value("Property", prop, "currency") or "") if prop else ""
	symbol = got.get("symbol")
	if symbol and got.get("currency") and got.get("currency") != own:
		text = re.sub(r"^(-?)\D*", lambda x: f"{x.group(1)}{symbol}", text, count=1)
	return {"amount": round(amount, 2), "text": text, "by": got.get("by"), "movement": got.get("movement")}


def _group_left(m: dict, pool: float, slack: float) -> dict:
	"""An _stay_balances row (`m`) of a room in house with what its group's bill still lacks after the money its rooms
	paid outside Kamra's bills beyond their own (`pool` and `slack`, _outside_in_groups' `spare`): what the last one to
	leave will be asked of that bill. `group_owes`, of one that is not the last in; `group_left`, of the last one, whose
	`group_part` stays as the bill has it, as it is in its `due`. The page said the group owed 600 with 250 of them in
	Caja Mayor, and the check-out asked 350 (69F)."""
	if pool <= _CENT:
		return m
	out = dict(m)
	for key, said in (("group_owes", "group_owes"), ("group_part", "group_left")):
		if (lacks := flt(m.get(key))) > 0:
			left = round(lacks - pool, 2)
			out[said] = left if left > max(_CENT, slack) else 0.0
	return out


def _own_reach(o: dict, due: float) -> float | None:
	"""Of the movement of a group's room that pays its own nights (`o`, reservation_state.paid_outside_bills_of), what it
	can settle still of the room's own bill (`due`), as its check-out does: what the room owed of its own when the amount was set
	(`upto`), whatever the amount, or what is left of the amount if that is more (D-HR-165, 73D); less what it paid of others
	that left and no longer has (_short_for_others, 77B). None without `upto`: all."""
	reach, own = _upto(o), _short_for_others(o, due)[0]
	return reach if not own else round((due if reach is None else min(due, reach)) - own, 2)


def _upto(o: dict) -> float | None:
	"""`_own_reach` before what it paid of others."""
	if o.get("upto") is None:
		return None
	return round(max(0.0, flt(o["upto"]), flt(o.get("amount")) - flt(o.get("elsewhere"))), 2)


def _short_for_others(o: dict, due: float, ended: bool = False) -> tuple[float, float]:
	"""What the movement of a group's room that settled bills of others too (`on_others`, only of a group whose rooms each pay
	their own) lacks to pay its own room's bill (`due`), its amount lowered, moved or given back since: (what of it that bill of
	its own is asked, what is beyond that bill). The desk typed 600 for two rooms, one left paid, the amount was put right to
	500, and nobody asked the 100: a movement pays its own room whatever its amount (D-HR-153), with money that had gone on
	the other's (77B). One that paid only its own is as it was; nothing within a dollar and the exchange. Worked out each time:
	it follows the amount up and down. `ended`, nobody is left to ask what was given back by a note since (74D)."""
	if not o.get("on_others"):
		return 0.0, 0.0
	left = flt(o.get("amount")) - flt(o.get("elsewhere")) + (flt(o.get("given_there")) if ended else 0.0)
	own = due if (reach := _upto(o)) is None else min(due, reach)
	if (short := round(own - left, 2)) <= 1.0 + flt(o.get("margin")):
		return 0.0, 0.0
	return round(min(short, own), 2), round(max(0.0, short - own), 2)


def _outside_in_groups(money: dict, rooms: dict, got: dict, live: tuple, spare: dict | None = None,
                       free: dict | None = None, leaves: dict | None = None, asks: dict | None = None,
                       by_last: dict | None = None, charged: str | None = None, late: dict | None = None,
                       count_late: bool = True) -> dict:
	"""{room: what of its bill the money its group's rooms paid outside Kamra's bills pays}, as the check-out of the
	last of them settles it (the app that records it, HR-510; D-HR-153/165): a movement pays its own room's bill whole,
	whatever its amount (of one that pays its own nights, what it owed when the amount was set: _own_reach), and what it has beyond that (its `amount`, without what it settled already, on the group's bill or
	another room's too (`elsewhere`), nor what of Kamra's it includes) pays what the rooms owe of the group's bill and the others, its own room's part first and then the
	others, by name, up to where it reaches; what is missing is asked unless it is within the `slack` (a dollar, and the
	exchange). Of a room's `due`, its part of the group's bill (`group_share`, of one to come; `group_part`, of the last
	one in) is not its own bill's. A room its platform's virtual card pays is the card's to pay, unless its own movement
	was that card (`card` True, «Sí»): then, as on its own, it pays the card and the stay whole, never what the desk typed
	(extras), whatever its amount (HR-553i, as saldo._settle_own's `card_only`), and none of it goes to the others: it is
	the platform's money, and what it brought beyond its own room goes back to that card (the check-out says so). Counted
	for the others, a mate's page and «Hoy» told as paid what its check-out then asked (review 67C). Its guest's own money («No», `card` False) pays their own
	part (the tax of their document, the extras) by its amount, never the card, and only what it has beyond goes to the
	group (D-HR-165, as the check-out's `_settle_own` and then `_settle_rest`); that part is in what this returns, for
	_paid_outside's `caja_guest` (HR-553m: else the screens counted it twice). The rooms not in `money` are worked out
	here, so the drawer and «Hoy» tell the same. What the group's bill lacks and is in no room's `due` (`group_owes`,
	with more than one in house) is paid before what the other rooms owe of their own, as the check-out does
	(saldo._settle_with_another): the same money paid both (69F). The `slack` forgives what is missing of the group's bill
	only: of what another room owes of its own, the check-out asks all that money does not reach (as _settle_with_another
	does), and a small minibar said 0 (70B). And of the last room in, while the group's bill has money over (`over_apart`),
	its check-out pays nothing of its own with that money, but what a virtual card's guest paid of their own there: it
	collects the room's own and gives the group's back, unless a room of the group left early (saldo._refund_due, _owes,
	_settle_own); the page said 0 to collect where it collects 40 (70B). `spare`, filled in: {group: (what its rooms' money has
	beyond their own, the slack)}, for _group_left; `free`, {group: what is left of that money once every room is paid};
	`leaves`, {group: (what the last check-out will say is left there, where, {room: what of it is in its movement})}: all that is left of its movements
	(`left_there`) less what its rooms still owe, one that brought less than its room cost taken off, beyond a dollar and
	the exchange (saldo._left_over, 74A), and less the fees of its rooms that will not come, which that money covers first: what
	of each is in what this returns, on that room (group_money.fees_alone, 76B); `asks`, {room: {"amount": what it is asked
	besides its `due`, "of": {the room of each movement: how much}}}: what a movement paid of others that left and no longer has,
	beyond its own room's bill (_short_for_others), on its own room while that is to come or in, or else on the one that
	leaves last, or, with nobody left, on its own; `amount`, less what the others' money left over covers of it (77B); `by_last`,
	{room that will not come: what of its fee nobody paid the last one in is asked already, with the group's bill}: asked once (78C).
	What a room that left owes (a minibar charged after its check-out, _owed_after_leaving) is paid too while one of its group is
	to come or in, if that money has something over (`count_late`): its own movement first, then the others', as if charged before it
	left. Its page and its link asked all 44 and another room's said 40 to give back (110B). `late`, filled in: {room that left: what it pays}."""
	from kamra.api import _stay_balances

	def platforms(r, o) -> bool:
		"""The movement is its room's platform's virtual card («Sí»): its money pays that room only."""
		return r.ota_collect == VIRTUAL_CARD and o.get("card") is True

	pools: dict = {}
	for n, o in got.items():
		r = rooms.get(n)
		if r and r.group_booking and o.get("amount") is not None and not platforms(r, o):
			pools.setdefault(r.group_booking, [0.0, 0.0])[1] += flt(o.get("slack"))
	cards = {n for n, o in got.items() if (r := rooms.get(n)) and r.group_booking and r.status in live and platforms(r, o)}
	# one its platform's virtual card pays, with money of its guest's own («No»): that pays their part first (HR-553m)
	guests = {n for n, o in got.items() if (r := rooms.get(n)) and r.group_booking in pools
	          and r.ota_collect == VIRTUAL_CARD and o.get("card") is False and o.get("amount") is not None}
	if not pools and not cards:
		return {}
	early = {r.group_booking for r in rooms.values() if r.get("booked_check_out_date")}
	owing = [r for r in rooms.values() if r.group_booking in pools and r.status in live and r.ota_collect != VIRTUAL_CARD]
	# and with its card charged and no movement of its own, what its guest owes (the extras), which its check-out pays with what is
	# over in the others' (saldo._settle_with_another): every screen, and a payment link, asked those 100 again (97G)
	extras = [r for r in rooms.values() if r.group_booking in pools and r.status in live and r.ota_collect == VIRTUAL_CARD and r.name not in got]
	need = [r.name for r in [*owing, *extras]] + sorted(cards | guests)
	rows = {n: money[n] for n in need if n in money}
	rows.update({n: m for n, m in _stay_balances([n for n in need if n not in rows]).items()
	             if not m.get("unknown")} if any(n not in rows for n in need) else {})
	rows = {n: _own_part(m) for n, m in rows.items()}  # what each owes of its own (68N-8)
	# before the card is charged too, what they owe beyond it: it said 100 to give back that pay them (104A). `charged`, its
	# `due` comes without the card already
	waits = {r.name: 0.0 if r.name == charged else max(0.0, card_due(r.name)) for r in extras
	         if flt((rows.get(r.name) or {}).get("due")) > _CENT}
	extras = sorted((r for r in extras if r.name in waits and flt(rows[r.name]["due"]) - waits[r.name] > _CENT), key=lambda r: r.name)
	alone = {r.name for r in [*owing, *extras] if flt((rows.get(r.name) or {}).get("over_apart")) > 0 and r.group_booking not in early}
	dues = {n: 0.0 if n in alone else max(0.0, round(flt(m.get("due")) - waits.get(n, 0.0), 2)) for n, m in rows.items()}
	left_owing = _owed_after_leaving(money, rooms, pools, cards | guests, charged) if count_late else {}
	if left_owing:  # only of a group with money over once all the rest is paid: with none, each is asked as it was
		over: dict = {}
		_outside_in_groups(money, rooms, got, live, free=over, charged=charged, count_late=False)
		left_owing = {n: x for n, x in left_owing.items() if flt(over.get(rooms[n].group_booking)) > _CENT}
	own: dict = {}
	beyond: dict = {}  # {group: {room: what its movement paid of others, no longer has and its own bill does not ask}}
	inside = {r.group_booking for r in owing}  # with somebody still to ask
	for n, o in got.items():
		r = rooms.get(n)
		if not (r and (r.group_booking in pools or n in cards)):
			continue
		whole = bill = 0.0
		if n in dues:  # one that owes (`owing`), or its card charged with its own movement (`cards`)
			m = rows[n]
			mine = flt(m.get("due")) - flt(m.get("group_share")) - flt(m.get("group_part"))
			whole = bill = own[n] = round(min(dues[n], max(0.0, mine)), 2)  # its own bill: whole, whatever its amount
			if n in cards:  # the card and the stay, not the extras: the guest still owes them (D-HR-170), less what they paid.
				# The card's part whole, beyond what the bill owes, as the check-out (saldo._settle_own, 67F): what the guest
				# paid over their own goes back to them. Topped at the bill, the page said Caja paid less than the card's part
				# and nothing went back, where the check-out gave it back (68-K1, L67-d3-1)
				# In their favour, by what they paid for the nights an early departure took off (_typed_left below 0): the
				# movement still pays what it did before they left, and that money goes back to them whole (L68-d2-1)
				# Before arrival, the balance before its stop at 0 (_unstopped, L68b-d-3)
				# What pays the others' nights is theirs too (69A), also what the figures took to the group's bill already
				# (`moved_ahead`): what they paid here (_typed_left) still counts it, and 30 more went back than at the check-out (69I)
				u = round(_unstopped(r, m) - flt(m.get("for_others")) - flt(m.get("moved_ahead")), 2)
				own[n] = round(max(card_due(n), min(u, mine + u - flt(m.get("due"))) - _typed_left(r, o)), 2)
			elif n in guests:  # their own part (the tax of their document, the extras), by its amount, never the card: only
				# what the money has beyond goes to the group's bill (D-HR-165), not to the guest after the card too (HR-553m).
				# What was charged to the card beyond what it pays for now (the stay was cut short) is the card's and goes back
				# to it (over_on_card, as the check-out): it is not owed to the guest, and their money still pays their own.
				# Netted against it, all their money went to the group and their check-out asked them their own again (67E)
				# Before arrival, its balance before the stop at 0 (_unstopped), as over_on_card reads it and as once in house:
				# stopped, the money beyond their part of a stay cut short below what the platform sold went back to the guest
				# on the page and «Hoy», and in house to the group's bill, as the check-out does (review 68u, 🟠 2)
				over = over_on_card(r, m)[0]
				if over:
					whole = round(min(max(0.0, _unstopped(r, m) + over), max(0.0, mine + over)), 2)
				whole = own[n] = round(min(max(0.0, flt(o["amount"])), max(0.0, whole - card_due(n))), 2)
			elif (reach := _own_reach(o, bill)) is not None:  # what its bill went up by since the amount was set is asked (73D)
				whole = own[n] = min(whole, reach)
		elif n in left_owing and o.get("amount") is not None:  # it left: what it owes, as far as its own money still reaches
			whole = own[n] = round(min(left_owing[n], max(0.0, flt(o["amount"]) - flt(o.get("elsewhere")))), 2)
		if r.group_booking in pools and o.get("amount") is not None and not platforms(r, o):
			pools[r.group_booking][0] += max(0.0, flt(o["amount"]) - flt(o.get("elsewhere")) - whole)
			if rest := _short_for_others(o, bill, ended=r.group_booking not in inside)[1]:
				beyond.setdefault(r.group_booking, {})[n] = rest
	if spare is not None:
		spare.update({g: (round(pool[0], 2), pool[1]) for g, pool in pools.items()})
	lacks, asked = dict.fromkeys(pools, 0.0), dict.fromkeys(pools, 0.0)  # of the group's bill; in the rooms' `due`
	owe = {r.name for r in [*owing, *extras]}
	for n, m in {**money, **rows}.items():
		if (g := rooms[n].group_booking if n in rooms else None) in pools:
			lacks[g] = max(lacks[g], flt(m.get("group_owes")))
			if n in owe:
				asked[g] += max(0.0, flt(m.get("group_share"))) + max(0.0, flt(m.get("group_part")))
	left_by_main: dict = {}
	for g in pools:  # the main one left and the rest still to come: what it left on the group's bill is in nobody's figures
		# (97B), also with a room in house that bill does not pay (a virtual card's): it was told as over there (97F)
		here = {r.status for r in rooms.values() if r.group_booking == g}
		if "Checked Out" in here and here & set(_TO_COME):
			from kamra.group_money import position_in_the_end
			more = position_in_the_end(g).with_the_last()
			lacks[g] = lacks[g] or asked[g] + more
			left_by_main[g] = min(more, pools[g][0])  # what the rooms' money pays of it, and they are asked instead
	for g, pool in pools.items():
		pool[0] = max(0.0, round(pool[0] - max(0.0, lacks[g] - asked[g]), 2))
	out: dict = {n: own[n] for n in cards | guests if n in own}
	owing = sorted(owing, key=lambda r: (r.name not in got, r.name))
	first: dict = {}
	for r in owing:  # while the main room's money waits for the group's bill, that bill first, as its check-out pays it (69A)
		if (rows.get(r.name) or {}).get("share_first"):
			pool = pools[r.group_booking]
			first[r.name] = min(pool[0], flt(rows[r.name]["group_share"]), max(0.0, dues[r.name] - own.get(r.name, 0.0)))
			pool[0] -= first[r.name]
	for r in [*owing, *extras]:
		pool = pools[r.group_booking]
		if first.get(r.name):
			own[r.name] = round(own.get(r.name, 0.0) + first[r.name], 2)
		due = round(dues.get(r.name, 0.0) - own.get(r.name, 0.0), 2)
		m = rows.get(r.name) or {}
		# its part of the group's bill first, forgiven within the slack; then its own, to the cent
		part = min(due, max(0.0, flt(m.get("group_share")) + flt(m.get("group_part")) - first.get(r.name, 0.0)))
		take = min(part, pool[0])
		pool[0] -= take
		pays = part if part - take <= pool[1] else take
		take = min(round(due - part, 2), pool[0])
		pool[0] -= take
		out[r.name] = round(own.get(r.name, 0.0) + pays + take, 2)
	for g, short in beyond.items():
		stays = [r for r in owing if r.group_booking == g]
		at: dict = {}
		for n, rest in short.items():
			at.setdefault(n if not stays or n in owe else _leave_last(stays)[-1], {})[n] = rest
		for room, of in at.items():  # after what the rooms owe of their own, with what is left of the others' money
			take = min(sum(of.values()), pools[g][0])
			pools[g][0] -= take
			if asks is not None:
				asks[room] = {"amount": round(sum(of.values()) - take, 2), "of": of}
	gone: dict = {}
	for n in sorted(left_owing):  # and last, with what is left of the others', what those that left owe
		pool = pools[rooms[n].group_booking]
		take = min(round(left_owing[n] - own.get(n, 0.0), 2), pool[0])
		pool[0] -= take
		if (pays := round(own.get(n, 0.0) + take, 2)) > _CENT:
			out[n] = gone[n] = pays
	if late is not None:
		late.update(gone)
		for n in guests if count_late else ():  # and one with its guest's own money beside its virtual card, counted above already
			g = rooms[n].group_booking
			if rooms[n].status == "Checked Out" and own.get(n, 0.0) > _CENT and any(
					r.status in _OUTSIDE_COUNTS for r in rooms.values() if r.group_booking == g) and pools[g][0] + own[n] - sum(
					max(0.0, dues.get(r.name, 0.0) - out.get(r.name, 0.0)) for r in [*owing, *extras] if r.group_booking == g) > _CENT:
				late[n] = own[n]
	if free is not None:
		free.update({g: round(pool[0], 2) for g, pool in pools.items()})
	if leaves is not None:
		from kamra.group_money import fees_alone, in_the_end
		mine: dict = {g: [o for n, o in got.items() if n in rooms and rooms[n].group_booking == g] for g in pools}
		for g, there in mine.items():
			if any(o.get("ask") or (o.get("card") is not True and o.get("left_there") is None) for o in there):
				continue  # whose it was, or its exchange rate, is not known yet
			left = sum(flt(o.get("left_there")) for o in there) - max(0.0, lacks[g] - asked[g]) \
				- sum(dues.get(r.name, 0.0) for r in [*owing, *extras] if r.group_booking == g) \
				- sum(own.get(n, 0.0) for n in guests if rooms[n].group_booking == g) \
				- sum(x for n, x in gone.items() if rooms[n].group_booking == g)
			slack = 1.0 + sum(flt(o["margin"]) if "margin" in o else max(0.0, flt(o.get("card_slack")) - 1.0) for o in there)
			ended = left <= slack and any(r.status in ENDED for r in rooms.values() if r.group_booking == g)
			if (left > slack or ended) and (group := in_the_end(g)):  # and the fees of the rooms that will not come it pays then
				fees, more = group.unpaid_fees(), max(0.0, lacks[g] - asked[g])
				due = apart = sum(f.balance for f in fees)
				if due:
					apart = _fees_apart(group, max(lacks[g], asked[g]))
					has = left + due - apart  # before any of them: what it covers, their pages do not ask, as with no main room (77B)
					for f in fees if has > slack else ():
						pays = round(min(f.balance, max(0.0, has)), 2)
						out[f.reservation] = round(out.get(f.reservation, 0.0) + pays, 2)
						has -= f.balance
					if by_last is not None:
						by_last.update({**{f.reservation: 0.0 for f in fees}, **_in_what_is_asked(group, asked[g] + left_by_main.get(g, 0.0), out)})
				if left > slack:
					left -= min(apart, max(0.0, due - more))
			elif left > slack:  # each room on its own: what is over covers them, and their pages do not ask it
				for room, _folio, owed in fees_alone(g):
					pays = round(min(owed, max(0.0, left)), 2)
					out[room] = round(out.get(room, 0.0) + pays, 2)
					left -= owed
			if left > slack:  # and what the guest of a room its virtual card pays owes of their own, which that money pays then;
				# with their card charged there («Sí»), what it settles beyond what it brought
				own_part = [r for r in rooms.values() if r.group_booking == g and r.status in live and r.ota_collect == VIRTUAL_CARD
				            and r.name not in guests and r.name not in cards and r not in extras and card_due(r.name) <= _CENT]
				left -= sum(max(0.0, flt(m.get("due"))) for m in _stay_balances([r.name for r in own_part]).values()) if own_part else 0.0
				left -= sum(max(0.0, flt(got[n].get("settled")) + own.get(n, 0.0) - flt(got[n]["written_amount"])) for n in got
				            if n in rooms and rooms[n].group_booking == g and platforms(rooms[n], got[n]) and got[n].get("written_amount"))
			if left > slack:
				by = [o["by"] for o in there if flt(o.get("left_there")) > _CENT]
				# and in which movements: what each has beyond what its own room owes, first a virtual card's guest's (none of the
				# group's bill is theirs, and the others' may be paying it), then the most (97E)
				rest, at = round(left, 2), {}
				for _card, x, n in sorted(((rooms[n].ota_collect == VIRTUAL_CARD, flt(o.get("left_there")) - own.get(n, 0.0), n)
				                           for n, o in got.items() if n in rooms and rooms[n].group_booking == g), reverse=True):
					if (part := round(min(rest, x), 2)) > _CENT:
						at[n], rest = part, rest - part
				leaves[g] = (round(left, 2), by[0] if len(there) == 1 else by[0].rsplit(" ", 1)[0], at)
	return out


def _owed_after_leaving(money: dict, rooms: dict, groups, known: set, charged: str | None = None) -> dict:
	"""{room that left: what its guest still owes of its own bill, not its group's nor its platform's virtual card's} of these
	`groups` with one still to come or in: once all left, what was over was told to give back at the last check-out, which
	pays these first. `known`: rooms whose own money is counted already; `charged`, as in _outside_in_groups."""
	from kamra.api import _stay_balances

	going = {r.group_booking for r in rooms.values() if r.status in _OUTSIDE_COUNTS}
	left = [n for n, r in rooms.items() if r.status == "Checked Out" and r.group_booking in groups and r.group_booking in going and n not in known]
	left = frappe.get_all("Folio", filters={"reservation": ("in", left), "folio_type": "Guest", "balance": (">", _CENT)},
	                      pluck="reservation", distinct=True) if left else []
	rows = {n: money[n] for n in left if n in money}
	rows.update(_stay_balances([n for n in left if n not in rows]) if len(rows) < len(left) else {})
	out = {}
	for n, m in rows.items():
		if not m.get("unknown"):
			m = _own_part(m)
			out[n] = round(flt(m.get("due")) - max(0.0, flt(m.get("group_share"))) - max(0.0, flt(m.get("group_part")))
			               - (card_due(n) if rooms[n].ota_collect == VIRTUAL_CARD and n != charged else 0.0), 2)
	return {n: x for n, x in out.items() if x > _CENT}


def _others_owe(reservation: str, group: str) -> float:
	"""What the other rooms of a group cost beyond what was paid on them and on the
	group's bill: the live ones their price, one that will not come its fee."""
	return _others_owe_of({reservation: group})[reservation]


def _others_owe_of(rooms: dict) -> dict:
	"""{room: _others_owe} of these rooms ({room: its group}), worked out at once."""
	if not rooms:
		return {}
	asked = " UNION ALL ".join(["SELECT %s AS room, %s AS grp"] * len(rooms))
	return {room: max(0.0, flt(owe)) for room, owe in frappe.db.sql(
		"""SELECT x.room,
		          COALESCE(SUM(GREATEST(0, IF(r.status IN ('Cancelled', 'No Show'), COALESCE(f.charged, 0),
		                                      COALESCE(r.amount_after_tax, 0)) - COALESCE(f.paid, 0))), 0)
		          - COALESCE(MAX(g.paid), 0)
		   FROM (""" + asked + """) x
		   LEFT JOIN (SELECT group_booking, SUM(payments_total) AS paid FROM `tabFolio`
		              WHERE folio_type = 'Group' GROUP BY group_booking) g ON g.group_booking = x.grp
		   LEFT JOIN `tabReservation` r ON r.group_booking = x.grp AND r.name != x.room
		     AND r.status IN ('Confirmed', 'Pending Payment', 'Held', 'Checked In', 'Cancelled', 'No Show')
		   LEFT JOIN (SELECT reservation, SUM(payments_total) AS paid, SUM(grand_total) AS charged FROM `tabFolio`
		              WHERE folio_type = 'Guest' GROUP BY reservation) f ON f.reservation = r.name
		   GROUP BY x.room, x.grp""", [v for room, group in rooms.items() for v in (room, group)])}


def _owes_refund(status: str | None, collector: str | None, due: float, money: dict) -> bool:
	"""Whether the hotel has money to give back for a booking: it was cancelled, or
	did not come, with credit, or costs less than was paid. What a platform collected itself is
	the platform's to return: there, only what the guest paid here for a booking
	since ended, or of their own and no longer owe (party_back). One that left with its virtual card to charge
	(`card_left`): once charged, what the guest paid instead. What a group has over is told on one of its rooms, gone or not.
	One that left on its own: what its bill has in its guest's favour since (`gone_back`, 110E)."""
	return due < -_CENT and (status in ENDED or "over" in money or money.get("card_left") or money.get("gone_back") or (
		(collector != PLATFORM or flt(money.get("guest_back")) > _CENT) and status in (*_TO_COME, "Checked In")))


def card_due(reservation: str, guess: bool = True) -> float:
	"""What to charge the platform's virtual card now: what it pays for
	(_card_holds) less what was charged to it (_card_charged). The extras and
	the tax the guest's document added are the guest's own; and what the guest
	paid here is theirs, not the card's: when they paid their own part, or more
	(a night the hotel added and they did not use), the card is still charged
	the whole of its part, which may be more than the stay owes, and what the
	guest paid over then goes back to them. With a card that comes without the
	commission (NET_CARD), what went back to it for an allowance is not asked
	of it again; one given back whole is asked for all of its part. With none marked, one
	charged at the desk of just what the card brought then, before the platform sold other
	nights (_charged_then), is not asked of it again either. Not `guess`: only what the desk said
	was the card's counts (card_asks). Once a stay for a list (one_load)."""
	load = frappe.flags.get(ONE_LOAD)
	if not load or reservation not in load.rows:
		return _card_due(reservation, guess)
	if (reservation, bool(guess)) not in load.card_dues:
		load.card_dues[reservation, bool(guess)] = _card_due(reservation, guess)
	return load.card_dues[reservation, bool(guess)]


def _card_due(reservation: str, guess: bool = True) -> float:
	res = _reservation(reservation)
	pays = _guest_payments(res)
	charged = _card_net(res, pays) or (_charged_then(res, pays) if guess else 0.0)
	left = max(0.0, round(_card_holds(res) - charged, 2))
	# nor of one that left with it to charge (left_uncharged), once charged: what went back for a discount was asked over and over
	if left > _CENT and (_nets_commission(res) or left_uncharged(res)):
		left = max(0.0, round(left - min(_card_moves(res, pays)[1], _allowances(res)), 2))
	return left


def _charged_then(res, pays) -> float:
	"""What is kept of the payment that the one rule of whose each payment is (_cards_payments)
	gives to the platform's virtual card because it is just what the card brought when it was
	taken, the platform having sold other nights since (_brought_then). One that is just what
	the card brings now may be the guest's own while the stay goes on: the card is still asked."""
	if res.get("ota_collect") != VIRTUAL_CARD or not (cards := _cards_payments(res, pays)):
		return 0.0
	whole = _reservation(res.name)
	whole.status = OPEN[0]  # as in _cards_payments; never saved
	then = {p.name for p in pays if p.name in cards and not is_virtual_card_payment(p)
	        and any(abs(flt(p.amount) - x) <= _CENT for x in _brought_then(whole, p))}
	return _kept_of(pays, then)


def guest_part(res, due: float) -> float:
	"""What of the `due` left on a stay the guest is asked for: all but what is left
	to charge to the platform's virtual card (card_due) and, of a fee, the commission
	its bill gets once the card is charged (follow_card). When the stay owes less than
	that and the hotel took a payment of that amount without the card's mark, that
	payment was the card's: what is left is the guest's. Less, either way, what their own money outside Kamra's
	bills still has (guests_outside_left): it pays their part first, by its amount. Its exchange rate is asked for if
	not at hand, as the check-out does: what reads this is one stay's link, bill or «Pago», never a list, and without it,
	once the rate was no longer kept, they asked the guest again for all their part (HR-553n)."""
	card = card_due(res.name) if res.get("ota_collect") == VIRTUAL_CARD else 0.0
	# and what their own money outside Kamra's bills (Caja Mayor, «No») still has: it pays their part first, by its
	# amount, before the card or after it (D-HR-170/172; HR-553l)
	theirs = guests_outside_left(res, ask=True)
	if card <= _CENT or (flt(due) < card - _CENT and _taken_unmarked(res.name, card)):
		return max(0.0, round(flt(due) - theirs, 2))
	doc = _reservation(res.name)
	waits = _card_fee(doc) if doc.status in ENDED and not platform_payment_lines(doc.name) else 0.0
	# and, before the card too, what another room's money of its group will pay of it once charged (97G): the guest's link asked it again
	return max(0.0, round(flt(due) - card - waits - theirs - _mates_pay(res, flt(due) - card), 2))


def _mates_pay(res, due: float) -> float:
	"""Of the `due` the guest of a room its virtual card pays owes of their own, what is over in Caja Mayor of its group's other
	rooms, which its check-out takes once the card is charged (_outside_in_groups, `charged`)."""
	from kamra.api import _stay_balance
	from kamra.reservation_state import paid_outside_bills_of

	if due <= _CENT or not res.get("group_booking"):
		return 0.0
	rooms = {r.name: r for r in frappe.get_all("Reservation", filters={"group_booking": res.group_booking}, fields=[
		"name", "status", "ota_collect", "group_booking", "booked_check_out_date", "check_out_date"])}
	got = paid_outside_bills_of(list(rooms))
	if not got or res.name in got or (money := _stay_balance(res.name)).get("unknown"):
		return 0.0
	return flt(_outside_in_groups({res.name: {**money, "due": due}}, rooms, got, _OUTSIDE_COUNTS, charged=res.name).get(res.name))


def _taken_unmarked(reservation: str, card: float) -> bool:
	"""Whether one payment on the guest's bills of a stay, not marked as the
	card's nor given back since, is of `card`, to the cent, and by a card at the
	desk: cash, a transfer or a payment link is the guest's, however much it is."""
	res = _reservation(reservation)
	pays = _guest_payments(res)
	for p in _by_desk_card(res, pays):
		kept = flt(p.amount) + sum(flt(x.amount) for x in pays if flt(x.amount) < 0 and x.refund_of == p.name)
		if abs(kept - card) <= _CENT:
			return True
	return False


def _by_desk_card(res, pays) -> list:
	"""The payments of a stay taken by a card at the desk and not marked as the
	platform's virtual card's nor said to be the guest's own card (guest_card, card_asks): they
	may have been charged to it."""
	from kamra.localization import card_payment_modes, pack_for
	from kamra.payments import GATEWAY_KEY
	by_card = card_payment_modes(pack_for(res.property))
	return [p for p in pays if flt(p.amount) > _CENT and p.mode in by_card and p.payment_kind != "Security Deposit"
	        and not is_virtual_card_payment(p) and not p.get("guest_card") and not str(p.idempotency_key or "").startswith(GATEWAY_KEY)]


def card_asks(res, doc=None, pays=None) -> list[dict]:
	"""What the desk is asked about a booking the platform's virtual card pays for (D-HR-169): each
	payment taken by a card at the desk with neither the card's mark nor said to be the guest's own
	card (_by_desk_card), and not given back whole, while that card is still to charge by what the
	desk said (card_due, not guessing). Kamra takes none of them as the card's by itself: the desk
	answers (answer_card_payment). [{payment, folio, amount, date, mode}], oldest first; [] for a
	booking of any other collector, or with nothing to ask. `doc` and `pays`: the booking's document and its
	guest payments, when the caller has them already."""
	if res.get("ota_collect") != VIRTUAL_CARD:
		return []
	doc = doc or _reservation(res.get("name"))
	pays = _guest_payments(doc) if pays is None else pays
	asks = [{"payment": p.name, "folio": p.parent, "amount": flt(p.amount), "date": _iso(p.posting_date),
	         "mode": p.mode} for p in _by_desk_card(doc, pays) if _kept_of(pays, {p.name}) > _CENT]
	if not asks or card_due(doc.name, guess=False) <= _CENT:
		return []
	return asks


@frappe.whitelist(methods=["POST"])
@require_perm("Folio", "bill")
def answer_card_payment(payment: str, card: int | str) -> dict:
	"""The desk's answer to card_asks (D-HR-169): `card` 1, the payment was charged to the platform's
	virtual card, and carries the card's mark from now on (VIRTUAL_CARD_KEY), as if the box had been
	ticked when it was taken; 0, it was the guest's own card (guest_card), and the virtual card is
	still to charge. Only a payment that is asked about; the answer stands. What the platform kept of
	the fee follows the card (follow_card). {reservation, card, asks}: what is still to ask."""
	row = frappe.db.get_value("Folio Payment", {"name": payment, "parenttype": "Folio"},
	                          ["parent", "idempotency_key", "amount", "mode"], as_dict=True)
	folio = frappe.db.get_value("Folio", row.parent, ["reservation", "property", "folio_type"], as_dict=True) if row else None
	if not folio or not folio.reservation or folio.folio_type != "Guest":
		frappe.throw(frappe._("Payment not found."), frappe.DoesNotExistError)
	assert_property_access(folio.property)
	frappe.db.get_value("Reservation", folio.reservation, "name", for_update=True)  # one answer at a time
	res = frappe.get_doc("Reservation", folio.reservation)
	if payment not in {a["payment"] for a in card_asks(res)}:
		frappe.throw(frappe._("This payment was already answered or is no longer asked about."))
	card = cint(card)
	if card and outside_asks(res):  # a movement outside Kamra's bills may have been that card: that one first (HR-559b)
		frappe.throw(frappe._("Answer first, on the booking, whose card the payment was."))
	over = _taken_over(res)
	if card:
		frappe.db.set_value("Folio Payment", payment, "idempotency_key",
		                    VIRTUAL_CARD_KEY + (row.idempotency_key or payment), update_modified=False)
	else:
		frappe.db.set_value("Folio Payment", payment, "guest_card", 1, update_modified=False)
	# counted till now by a guess of whose card it was (money_moved)
	_keep_same_money(res, flt(res.get(SAME_MONEY)) + max(0.0, _taken_over(res)) - max(0.0, over))
	from kamra.localization import money_text
	from kamra.savings import log_action
	log_action("virtual_card_answer", "Folio", row.parent, folio.property, rationale=(
		f"{money_text(folio.property, row.amount)} by {row.mode}: "
		+ (f"{res.channel or 'OTA'} virtual card" if card else "the guest's own card")))
	follow_card(res.name)  # the commission the platform kept, after the card's money
	return {"reservation": res.name, "card": card, "asks": card_asks(res)}


# Reservation: who said the platform's virtual card of a stay that ended did not go through, and when (HR-557)
CARD_DECLINED_BY, CARD_DECLINED_ON = "ota_card_declined_by", "ota_card_declined_on"
# a stay in house cannot leave with the card's part owed but by the mark: it checks out with it to be claimed (HR-557b)
DECLINABLE = (*ENDED, "Checked In", "Checked Out")
# when a stay left with its card not charged, paid by its guest with money of their own (94A): written by its check-out only,
# so one that left before and whose card the desk charged without saying so is not asked again
CARD_LEFT_ON = "ota_card_left_on"


def left_uncharged(res) -> bool:
	"""Whether a stay left with the platform's virtual card to charge, its guest having paid it (CARD_LEFT_ON). It is
	then as one that ended is (card_first, D-HR-170): the card is charged whole, and what the guest paid goes back after."""
	return res.get("status") == "Checked Out" and res.get("ota_collect") == VIRTUAL_CARD and bool(res.get(CARD_LEFT_ON))


def leaves_uncharged(res) -> float:
	"""Of a stay about to leave, its bills settled, what its virtual card still has to pay and the guest paid instead with
	money of their own: what is to charge to the card, and goes back to the guest after. 0 for what nobody but the hotel
	paid (an allowance), and for a card charged in Caja Mayor («Sí», card_paid_outside)."""
	if res.get("ota_collect") != VIRTUAL_CARD or (card := card_due(res.name)) <= _CENT or card_paid_outside(res):
		return 0.0
	card -= 0.0 if _nets_commission(res) else _allowances(res)
	left = round(min(card, guests_own_money(res)), 2)
	return left if left > _CENT else 0.0


def left_uncharged_said(res) -> list[str]:
	"""What the desk is told of a stay that just left with its card to charge (left_uncharged), for who reads no
	check-out sheet: several at once from Today, a whole group. One whose card did not go through is claimed on its page."""
	if not left_uncharged(res) or card_declined(res):
		return []
	from kamra.checkin import _symbol
	from kamra.localization import Amount, money_locale
	card = Amount(card_due(res.name), money_locale(res.property))
	return [" ".join([
		frappe._("The guest paid {0}. Charge {1}{2:,.2f} to the virtual card, not to the guest.").format(
			res.get("channel") or frappe._("The OTA"), _symbol(res.property), card),
		frappe._("After that, {0}{1:,.2f} goes back to the guest.").format(_symbol(res.property), card)])]


def card_declined(res) -> bool:
	"""Whether the desk said the platform's virtual card of a stay that ended (a no-show, a late cancel), or of one in
	house or gone that could not leave otherwise (HR-557b), did not go
	through (mark_card_declined) and the card is still to charge: what it owes is the platform's to pay, to claim
	of it - not Today's to collect, and never the guest's. Once the card is charged its part after all, or what the
	platform pays is recorded as the card's, the mark says nothing any more."""
	return (bool(res.get(CARD_DECLINED_ON)) and res.get("ota_collect") == VIRTUAL_CARD
	        and res.get("status") in DECLINABLE and card_due(res.get("name")) > _CENT)


def _declined_by(res) -> dict:
	from frappe.utils import get_fullname
	return {"by": get_fullname(res.get(CARD_DECLINED_BY)) if res.get(CARD_DECLINED_BY) else None,
	        "on": str(res.get(CARD_DECLINED_ON))}


@frappe.whitelist(methods=["POST"])
@require_perm("Folio", "bill")
def mark_card_declined(reservation: str, declined: int | str = 1) -> dict:
	"""«The card did not go through» (HR-557, D-HR-171): the desk says the platform's virtual card of a stay that
	ended was refused. The stay leaves Today (to_collect) and its page says what the card owes is to be claimed from the
	platform (collection's card_declined). Nothing is charged to the guest for it, and nothing they paid with money
	of their own goes back for it: that still waits for the card (D-HR-170). Should the card go through after all,
	or the platform pay, it is charged or recorded as ever: the mark does not stand in the way. Who said it and
	when is kept; `declined` 0 takes it back (said by mistake). Only by whoever may charge the card (Folio bill).
	Never by the AI concierge (Kamra Agent), as Caja Mayor, nor taken back once the guest left: the card's part would stay
	on their page only, with nothing saying to claim it. {reservation, card_declined}: who said it and when, or None."""
	from kamra.credit import _is_agent
	if _is_agent():
		frappe.throw(frappe._("An AI agent can't say a virtual card did not go through. Ask the front desk."),
		             frappe.PermissionError)
	property = frappe.db.get_value("Reservation", reservation, "property")
	if not property:
		frappe.throw(frappe._("Reservation not found."), frappe.DoesNotExistError)
	assert_property_access(property)
	frappe.db.get_value("Reservation", reservation, "name", for_update=True)  # one at a time
	res = frappe.get_doc("Reservation", reservation)
	from kamra.localization import money_text
	from kamra.savings import log_action
	if cint(declined):
		if not res.get(CARD_DECLINED_ON):
			# nor one whose card the desk charged in Caja Mayor («Sí», card_paid_outside): nothing to claim (HR-553i). Of
			# one that ended too, which card_paid_outside does not look at (_OUTSIDE_COUNTS): its movement's «Sí» (HR-553j)
			from kamra.reservation_state import paid_outside_bills_of
			if res.ota_collect != VIRTUAL_CARD or not (res.status in (*ENDED, "Checked In") or left_uncharged(res)) \
					or (card := card_due(res.name)) <= _CENT or card_paid_outside(res) \
					or (res.status in ENDED and (paid_outside_bills_of([res.name]).get(res.name) or {}).get("card") is True):
				frappe.throw(frappe._("This booking has no virtual card left to charge."))
			frappe.db.set_value("Reservation", res.name, {CARD_DECLINED_BY: frappe.session.user,
			                                              CARD_DECLINED_ON: frappe.utils.now_datetime()},
			                    update_modified=False)
			log_action("virtual_card_declined", "Reservation", res.name, property, rationale=(
				f"{money_text(property, card)} to be claimed from {res.channel or 'OTA'}: its virtual card did not go through"))
	elif res.get(CARD_DECLINED_ON):
		if res.status == "Checked Out":
			frappe.throw(frappe._("The guest has left: what the virtual card owes stays to be claimed from the platform."))
		frappe.db.set_value("Reservation", res.name, {CARD_DECLINED_BY: None, CARD_DECLINED_ON: None},
		                    update_modified=False)
		log_action("virtual_card_declined_undone", "Reservation", res.name, property, rationale=(
			f"said by mistake: {res.channel or 'OTA'}'s virtual card is to charge again"))
	res.reload()
	return {"reservation": res.name, "card_declined": _declined_by(res) if card_declined(res) else None}


def card_due_today(res) -> float:
	"""What a payment taken now may charge the virtual card (card_due): nothing
	before the card's first day (ota_charge_from) of a booking still to come, and
	nothing on a booking of any other collector."""
	if res.get("ota_collect") != VIRTUAL_CARD:
		return 0.0
	first = res.get("ota_charge_from")
	if first and res.get("status") in _TO_COME and getdate(first) > _local_today(res.get("property")):
		return 0.0
	return card_due(res.get("name"))


def refuse_over_the_card(reservation: str, amount: float, balance: float) -> None:
	"""A payment marked as the virtual card's (VIRTUAL_CARD_KEY) is never more
	than what is left to charge to it (card_due), nor than what is left of the
	fee of a stay that ended (`balance`, its bill's): the rest is the guest's, and
	recorded as the card's nobody would ask the guest for it again. A card that
	comes without the commission (NET_CARD) may bring a little more than
	expected while it was not charged whole (_card_whole). While a card payment of the stay is asked
	whose it was (card_asks), or one taken outside Kamra's bills (outside_asks, HR-559b), nothing is: what is left on
	the card is not known until it is answered. Nor one of a stay whose card the desk charged outside Kamra's bills
	(card_paid_outside): that was the card's part."""
	res = frappe.get_doc("Reservation", reservation)
	if res.get("ota_collect") != VIRTUAL_CARD:
		return
	if card_asks(res) or outside_asks(res):
		frappe.throw(frappe._("Answer first, on the booking, whose card the payment was."))
	left = 0.0 if card_paid_outside(res) else card_due(reservation)
	if res.status in ENDED and not card_first(res):
		left = max(0.0, min(left, round(flt(balance), 2)))
	most = left
	if left > _CENT and _nets_commission(res) and flt(res.get("commission_amount")) > _CENT:
		most += round(_card_pays(res) * NET_CARD_BAND, 2)
	if flt(amount) <= most + _CENT:
		return
	if left <= _CENT:
		frappe.throw(frappe._("There is nothing left to charge to the virtual card."))
	from kamra.checkin import _symbol
	from kamra.localization import Amount, money_locale
	frappe.throw(frappe._("The guest paid {0}. Charge {1}{2:,.2f} to the virtual card, not to the guest.").format(
		res.get("channel") or frappe._("The OTA"), _symbol(res.property), Amount(left, money_locale(res.property))))


def _allowances(res) -> float:
	"""What the hotel took off the guest's bills of a stay."""
	load = frappe.flags.get(ONE_LOAD)
	return load.allowances[res.name] if load and res.name in load.allowances else _allowances_of([res.name])[res.name]


def _allowances_of(names) -> dict:
	"""{stay: _allowances} of these stays, read at once."""
	from kamra.folio import NOT_VOIDED
	out = dict.fromkeys(names, -0.0)  # as -flt() of a sum of nothing
	for name, total in frappe.db.sql(
			"""SELECT f.reservation, COALESCE(SUM(fc.total), 0) FROM `tabFolio Charge` fc JOIN `tabFolio` f ON f.name = fc.parent
			   WHERE f.reservation IN %s AND f.folio_type = 'Guest' AND fc.charge_type = 'Allowance'
			     AND """ + NOT_VOIDED + """
			   GROUP BY f.reservation""", (tuple(names),)):
		out[name] = -flt(total)
	return out


def card_pending(name: str, status: str | None, collector: str | None, money: dict) -> float:
	"""What is still to charge to the virtual card of a booking that is to come
	or in house (card_due), or that ended or left paid with the guest's own money
	(card_first, left_uncharged: `card_left` of api._stay_balances); 0 for any other. It comes before what the guest is
	owed: what they paid over their own part is given back once the card is
	charged, against their payment (checkout.checkout_context)."""
	if collector != VIRTUAL_CARD or (money or {}).get("over") or (money or {}).get("card_outside"):
		return 0.0
	# and one gone with the guest's money outside Kamra's bills, its card not charged (said not to go through, HR-557b)
	if status not in (*OPEN, "Checked In") and not ("caja_guest" in (money or {}) and status in (*ENDED, "Checked Out")) \
			and not (money or {}).get("card_left") \
			and not (status in ENDED and card_first(frappe._dict(name=name, status=status, ota_collect=collector))):
		return 0.0
	return card_due(name)


def guests_own_card(res, pays=None) -> float:
	"""What the hotel still has of the payments of a stay the desk said were the guest's own
	card, not the platform's virtual card (guest_card: «No», answer_card_payment)."""
	pays = _guest_payments(frappe._dict(name=res.get("name"))) if pays is None else pays
	return _kept_of(pays, {p.name for p in pays if p.get("guest_card") and flt(p.amount) > _CENT})


def guests_own_money(res, pays=None) -> float:
	"""What the hotel still has of what the guest paid a stay with money of their own: every payment
	of it that was neither charged to the platform's virtual card nor taken by a card at the desk and
	still to ask whose it was (_by_desk_card, card_asks) - cash, a transfer, a payment link, and one
	the desk said was the guest's own card (guests_own_card). A security deposit is not the stay's.
	While a card payment of the stay is asked whose it was, only what the desk said was the guest's
	own card: nothing is taken as the card's, nor as the guest's, before it is answered (D-HR-169)."""
	if not res.get("property"):
		res = frappe._dict(name=res.get("name"), property=frappe.db.get_value("Reservation", res.get("name"), "property"))
	pays = _guest_payments(res) if pays is None else pays
	if card_asks(frappe._dict(name=res.get("name"), ota_collect=VIRTUAL_CARD),
	             doc=res if isinstance(res, Document) else None, pays=pays):
		return guests_own_card(res, pays)
	asked = {p.name for p in _by_desk_card(res, pays)}
	return _kept_of(pays, {p.name for p in pays if flt(p.amount) > _CENT and not is_virtual_card_payment(p)
	                       and p.name not in asked and p.payment_kind != "Security Deposit"
	                       and not _is_platform_key(p.idempotency_key, res.name)})


def outside_asks(res) -> list[dict]:
	"""Of a stay its platform's virtual card pays, a payment the desk took by a card outside Kamra's bills and did not say
	whose card it was (reservation_state.paid_outside_bills_of, its `card` None, `ask`): asked as card_asks asks, on the
	booking (HR-559, D-HR-169), until it is answered, whatever the card owes: till then nothing charges nor marks the card
	and the stay does not leave, as it may have been that card (HR-559b). Its `movement` is the app's record of it."""
	if res.get("ota_collect") != VIRTUAL_CARD:
		return []
	from kamra.reservation_state import paid_outside_bills_of
	got = paid_outside_bills_of([res.get("name")]).get(res.get("name")) or {}
	return [got["ask"]] if got.get("card") is None and got.get("ask") else []


def guests_outside(res) -> float:
	"""What the guest of a stay its platform's virtual card pays paid with money of their own outside Kamra's bills
	(reservation_state.paid_outside_bills_of, `card` False), all of it, in the property's currency: like their money on
	the bill, it never pays the card, which is charged whole, and what it has beyond their own part goes back after
	(D-HR-170/172). For the no-show window and the cancellation letter, with the same figure as the booking's page."""
	if res.get("ota_collect") != VIRTUAL_CARD:
		return 0.0
	from kamra.reservation_state import paid_outside_bills_of
	got = paid_outside_bills_of([res.get("name")]).get(res.get("name")) or {}
	return round(max(0.0, flt(got.get("paid"))), 2) if got.get("card") is False else 0.0


def guests_outside_left(res, ask: bool = False) -> float:
	"""Of a stay its platform's virtual card pays, what the guest's own money outside Kamra's bills (Caja Mayor, `card`
	False of reservation_state.paid_outside_bills_of) has not paid yet of their bills nor gone back to them, in the
	property's currency: it pays their own part (the tax of their document, the extras) by its amount, never the card,
	and what it has beyond goes back once the card is charged (D-HR-170/172; HR-553l). 0 without its exchange rate;
	`ask`, the app asks for it if it does not have it at hand, as the check-out does (a link, «Pago»: HR-553n)."""
	if res.get("ota_collect") != VIRTUAL_CARD:
		return 0.0
	from kamra.reservation_state import paid_outside_bills_of
	got = paid_outside_bills_of([res.get("name")], ask=ask).get(res.get("name")) or {}
	if got.get("card") is not False or got.get("amount") is None:
		return 0.0
	return round(max(0.0, flt(got["amount"])), 2)


def card_first(res) -> bool:
	"""Whether a stay that ended is charged to the platform's virtual card for all of its part
	(card_due) before anything is given back, as one to come or in house is: the guest paid it with
	money of their own (guests_own_money) - cash, a transfer, a payment link, or a payment the desk
	said was their own card (guest_card). The platform was paid; what the guest paid here is theirs,
	and goes back once the card is charged, whatever the bill owes now (L59-1, L60). Only while the
	card was not charged its part of the fee itself: what the desk typed on the bill since (an extra,
	an advance the guest forfeited, FEE_ONLY) is the guest's to pay with their own money, not a reason
	to ask the card again. With none of those, a stay that ended asks the card for no more than its
	bill owes (collection)."""
	if left_uncharged(res):  # and so is one that left so: what it owes was worked out as it left (leaves_uncharged)
		return card_due(res.get("name")) > _CENT
	if res.get("ota_collect") != VIRTUAL_CARD or res.get("status") not in ENDED:
		return False
	doc = _reservation(res.get("name"))
	pays = _guest_payments(doc)  # read once: «Hoy» asks it of every stay of the card's that ended (L60-1)
	if guests_own_money(doc, pays) <= _CENT:
		return False
	doc.flags[FEE_ONLY] = True
	return _card_net(doc, pays) < _card_holds(doc) - _CENT


def back_after_card(res, due: float, card: float) -> float:
	"""What goes back to the guest of a stay, at `due` (collection's, before the card) once its
	virtual card is charged the `card` left to it, and the commission its bill gets then on a
	card that comes without it (follow_card): what they paid beyond their own part."""
	doc = _reservation(res.get("name"))
	waits = _card_fee(doc) if doc.status in ENDED and not platform_payment_lines(doc.name) else 0.0
	return max(0.0, round(flt(card) + waits - flt(due), 2))


def _card_charged(res) -> float:
	"""What was charged to the platform's virtual card for a stay, less what
	went back to it (_card_net over every guest bill of the stay)."""
	return _card_net(res, _guest_payments(res))


def _card_kept(res) -> float:
	"""_card_charged by the one rule of whose each payment is (_cards_payments): a
	payment of the card's that the desk did not mark counts too."""
	pays = _guest_payments(res)
	return _kept_of(pays, _cards_payments(res, pays))


def pays_by_the_card(reservation: str, pay) -> bool:
	"""Whether a payment just taken is the platform's virtual card's, so that the
	commission on the bill follows it (follow_card): marked as such or, on a stay that
	ended, one that _cards_payments says is."""
	if is_virtual_card_payment(pay):
		return True
	res = frappe.get_doc("Reservation", reservation)
	return res.status in ENDED and pay.name in _cards_payments(res, _guest_payments(res))


def _guest_payments(res) -> list:
	"""The payments on every guest bill of a stay, in the order they were taken."""
	load = frappe.flags.get(ONE_LOAD)
	if load and res.name in load.pays:
		return [frappe._dict(p) for p in load.pays[res.name]]
	return _guest_payments_of([res.name])[res.name]


def _guest_payments_of(names) -> dict:
	"""{stay: _guest_payments} of these stays, read at once."""
	out = {n: [] for n in names}
	for p in frappe.db.sql(
			"""SELECT p.name, p.mode, p.amount, p.payment_kind, p.idempotency_key, p.refund_of, p.guest_card,
			          p.posting_date, p.parent, f.reservation AS _stay
			   FROM `tabFolio Payment` p JOIN `tabFolio` f ON f.name = p.parent
			   WHERE p.parenttype = 'Folio' AND f.folio_type = 'Guest' AND f.reservation IN %s
			   ORDER BY p.creation ASC, p.idx ASC""", (tuple(names),), as_dict=True):
		out[p.pop("_stay")].append(p)
	return out


# frappe.flags: what a list of stays (to_collect) read once for every one of them (one_load)
ONE_LOAD = "kamra_one_load"


class Load:
	"""What the helpers of a stay read of it - its document, its guest payments, what its guest bills
	charged (_billed) and took off (_allowances), and its room type - read once for every stay a list looks at, not again for each
	stay and each helper (HR-541). Each one asking for the document gets a copy of its own, as from
	frappe.get_doc: one may change it (card_first's flags, _cards_payments' status), never another's.
	Only for what reads: a write in between would not be seen."""

	def __init__(self):
		from frappe.model.utils import is_virtual_doctype
		from kamra.reads import Memory
		self.memory = Memory()  # what is read once besides, for the check-outs worked out too (kamra.reads)
		self.memory.docs = self
		self.bills = None  # the bills of the stays in house, and their groups' (bill)
		self.rows, self.kids, self.pays, self.billed, self.allowances, self.room_types = {}, {}, {}, {}, {}, {}
		# card_due of each stay, and what an app says was paid outside Kamra's bills (paid_outside_bills_of): once a list
		self.card_dues: dict = {}
		self.outside: dict = {}
		# what _sent_before reads of a stay's history (channel_manager._history): once a list, at once for all
		self.histories: dict = {}
		self.tables = [(d.fieldname, d.options) for d in frappe.get_meta("Reservation").get_table_fields()
		               if not is_virtual_doctype(d.options)]

	def add(self, names) -> None:
		names = tuple(sorted({n for n in names if n and n not in self.rows}))
		if not names:
			return
		# with the other rooms of their groups: what a group owes is worked out from all of them
		groups = {g for g in frappe.get_all("Reservation", filters={
			"name": ("in", names), "group_booking": ("is", "set")}, pluck="group_booking")} - self.memory.groups
		if groups:
			names = tuple(sorted({*names, *(n for n in frappe.get_all("Reservation", filters={
				"group_booking": ("in", list(groups))}, pluck="name") if n not in self.rows)}))
		self.memory.stays.update(names)
		self.memory.groups.update(groups)
		self.bills = None
		for r in frappe.db.sql("SELECT * FROM `tabReservation` WHERE `name` IN %s", (names,), as_dict=True):
			self.rows[r.name], self.kids[r.name] = r, {f: [] for f, _ in self.tables}
		for field, child in self.tables:
			for c in frappe.db.sql(
					f"""SELECT * FROM `tab{child}` WHERE `parent` IN %s AND `parenttype` = 'Reservation'
					    AND `parentfield` = %s ORDER BY `parent`, `idx` ASC""", (names, field), as_dict=True):
				if c.parent in self.kids:
					self.kids[c.parent][field].append(c)
		self.pays.update(_guest_payments_of(names))
		self.billed.update(_billed_of(names))
		self.allowances.update(_allowances_of(names))

	def doc(self, name: str) -> Document:
		doc = frappe.get_doc({**self.rows[name], "doctype": "Reservation",
		                      **{f: [dict(c) for c in kids] for f, kids in self.kids[name].items()}})
		doc.flags.for_update = False  # as frappe.get_doc("Reservation", name) leaves it
		return doc


	def bill(self, name: str) -> tuple | None:
		"""(row, {table: lines}) of a bill to post on in a trial (folio.bill_doc), read at once with the others a stay in
		house of the list, or its group, posts on. None: not one of them, or a trial has written already."""
		from kamra.folio import bills_of
		if self.bills is None:
			if self.memory.own:
				return None
			stays = [n for n, r in self.rows.items() if r.status == "Checked In"]
			groups = {self.rows[n].group_booking for n in stays} - {None, ""}
			names = frappe.get_all("Folio", or_filters={
				"reservation": ("in", stays or [""]), "group_booking": ("in", list(groups) or [""])}, pluck="name")
			self.bills = bills_of(names) if names else {}
		return self.bills.get(name)


class one_load:
	"""While it is on, the stays of `load` are read from it (_reservation, _guest_payments, _billed,
	_allowances, _room_type). `None`: read from the database meanwhile (what posts to roll back reads
	what it posted, api._checkout_projection), but what its memory knows is still so (kamra.reads.Memory)."""

	def __init__(self, load: Load | None):
		self.load = load

	def __enter__(self) -> Load:
		from kamra.reads import MEMORY
		self.was = frappe.flags.get(ONE_LOAD), frappe.flags.get(MEMORY)
		frappe.flags[ONE_LOAD] = self.load
		if self.load:
			frappe.flags[MEMORY] = self.load.memory
		return self.load

	def __exit__(self, *exc) -> None:
		from kamra.reads import MEMORY
		frappe.flags[ONE_LOAD], frappe.flags[MEMORY] = self.was


def _reservation(name: str) -> Document:
	"""The booking's document, of its own (frappe.get_doc), from what this list read (one_load) if it did."""
	load = frappe.flags.get(ONE_LOAD)
	return load.doc(name) if load and name in load.rows else frappe.get_doc("Reservation", name)


def _room_type(name: str):
	"""A room type's document, read once for the list (one_load): only read, never changed."""
	load = frappe.flags.get(ONE_LOAD)
	if not load:
		return frappe.get_doc("Room Type", name)
	if name not in load.room_types:
		load.room_types[name] = frappe.get_doc("Room Type", name)
	return load.room_types[name]


def _card_net(res, payments) -> float:
	"""The card's part of these payments (paid_by_the_guest), less what went
	back to it: a refund set against a payment of the card's, up to its part."""
	parts = paid_by_the_guest(res, payments)
	card = {p.name: x.card for p, x in zip(payments, parts) if x.card > 0}
	back = {}
	for p in payments:
		if flt(p.amount) < 0 and p.get("refund_of") in card:
			back[p.refund_of] = back.get(p.refund_of, 0.0) - flt(p.amount)
	return round(sum(card.values()) - sum(min(card[n], x) for n, x in back.items()), 2)


def _iso(value) -> str | None:
	return str(getdate(value)) if value else None


def collection(res, money: dict) -> dict | None:
	"""What the drawer says about a booking's money: who collects and the state -
	ota_paid (the platform collected), to_collect (something is owed: before
	arrival, in house what will be owed at check-out, or a no-show / late-cancel
	fee), collected, refund_due (R10: a cancelled stay in credit, or one that
	costs less than was taken) or settled (nothing to take or give: ended, or
	somebody else still pays it, `covered`).
	None for a sale that waits as a request: it has no room to charge yet. A
	booking with no ota_collect is the hotel's own: only its refund_due."""
	collector = res.get("ota_collect")
	if (money or {}).get("unknown"):
		return None  # its bill could not be worked out now (api._stay_balances)
	money = _with_held({res.get("name"): money or {}})[res.get("name")]
	over, due = over_on_card(res, money)
	owes = due  # what the stay's bills owe: the card's part and the guest's own
	status = res.get("status")
	back = 0.0
	if (card := card_pending(res.get("name"), status, collector, money)) > _CENT:
		# what the guest paid by their own card, or of a stay that ended with money of their own, told before
		# the card is charged
		# and of money of the guest's own they paid outside Kamra's bills: that pays their own part by its amount, what
		# it lacks is still theirs to pay and what it has beyond goes back after the card too (_paid_outside, D-HR-172;
		# HR-553l: «whatever its amount» asked the guest nothing of what it lacked)
		outside = money.get("caja_guest")
		# (while a card payment is asked whose it was, what goes back after is not known: D-HR-169)
		if money.get("card_left") or guests_own_card(res) > _CENT or (outside is not None and not card_asks(res)) or card_first(res) \
				or flt(money.get("guest_back")) > _CENT:
			back = back_after_card(res, due - flt(outside), card)
		# the card first: what the guest paid over goes back after
		due = max(card, round(due - flt(outside), 2)) if outside is not None else max(due, card)
	ended = status in ENDED
	doc = frappe.get_doc("Reservation", res.get("name")) if collector == VIRTUAL_CARD or platform_keeps(res) else None
	fee = _card_fee(doc) if doc else 0.0
	if ended and collector == VIRTUAL_CARD and due > _CENT:
		due = min(due, card_due(res.get("name")) or due)  # the rest is the platform's commission, or the guest's
	if not collector and not _owes_refund(status, None, due, money):
		return None
	if status == "Requested" and due > _CENT:
		return None
	refund = 0.0
	if over:
		state, refund = "refund_due", over
	elif _owes_refund(status, collector, due, money):
		state, refund = "refund_due", round(-due, 2)
		if "over" in money:  # with what does not wait for its card, which did not go through: as the list tells it (95B)
			refund = round(refund + flt(money.get("back_now")), 2)
		if collector == PLATFORM and not ended and "over" not in money and not money.get("gone_back"):
			refund = min(refund, flt(money["guest_back"]))  # the rest is the platform's to return
	elif collector == PLATFORM:
		state = "settled" if ended else "ota_paid"
	elif due > _CENT:
		state = "to_collect"
	elif ended or flt(money.get("covered")) > _CENT:
		state = "settled"  # what a company, or its group's main room, still pays is not collected
	else:
		state = "collected"
	# the card was charged: what is left is the guest's own - also in Caja Mayor («Sí», `card_outside`), as Today says,
	# though it was said before not to go through: nothing is then claimed of the platform (HR-557d)
	if state == "to_collect" and collector == VIRTUAL_CARD and (money.get("card_outside") or not card_due(res.get("name"))):
		collector, fee = HOTEL, 0.0
	# the desk said its card did not go through: what the card owes is to be claimed from the platform (HR-557)
	declined = _declined_by(doc) if state == "to_collect" and collector == VIRTUAL_CARD and card_declined(doc) else None
	# and only that is claimed of it, as Today, the log and the check-out say: what the bills owe beyond it (the tax the
	# guest's document added, the extras, nights the hotel added) is the guest's own, paid at check-out (HR-557c)
	guest_owes = 0.0
	if declined and status not in ENDED:
		guest_owes = _their_own(res, owes, money)
		due = card_due(res.get("name"))
	elif state == "to_collect" and collector == VIRTUAL_CARD and status not in ENDED and card > _CENT:
		# to come or in house, what the card is charged, apart from what the guest owes of their own (the nights the hotel
		# added, the tax of their document, the extras), less what their money paid of it: «card X · guest Y», as the
		# check-out, «Hoy» and «Pago» split it. As one figure, the page told all of it as the card's (68-K1, L67-p-1)
		guest_owes = max(0.0, round(due - card, 2))
		due = card
	parts = _gone_parts(res, money) or refund_parts(res, refund)
	return {
		"collector": collector or HOTEL,
		"channel": res.get("channel"),
		"charge_from": _iso(res.get("ota_charge_from")),
		"free_cancel_until": None if status == "Checked In" else _iso(res.get("ota_free_cancel_until")),
		"state": state,
		"due": max(due, 0.0) if refund and not ended else due,
		"refund": refund,
		"refund_parts": parts,
		# what of it the guest is told is in their favour
		# (to collect: what goes back to them once the card is charged, of what they paid by their own card)
		"guest_refund": round((refund if collector != VIRTUAL_CARD else parts["guest"] if parts else back if state == "to_collect"
		                       else 0.0) + flt((money.get("outside_back") or {}).get("amount")), 2),
		# what the platform kept of the price (_card_fee)
		"card_fee": fee,
		# and what the card, or the guest at the hotel, pays without it
		"card_holds": _card_holds(doc) if fee else 0.0,
		# the card payments the desk is asked about first: whose they were (D-HR-169)
		# and the desk's card payment outside Kamra's bills, until it is answered (HR-559b: outside_asks), whatever
		# the card owes: it may have been that card, and nothing charges it nor the stay leaves till then
		"ask": card_asks(res) + ([money["outside_ask"]] if money.get("outside_ask") else []),
		# who said the card did not go through, and when: `due` is to be claimed from the platform (mark_card_declined)
		"card_declined": declined,
		# and what of `guest_refund` does not wait for it: it goes back before the guest leaves (back_now)
		"refund_now": flt(money.get("back_now")) if declined else 0.0,
		# and, with it or with the card still to charge (`due`, its part), what the guest owes of their own: never charged
		# to the card nor claimed of the platform (HR-557c, 68-K1)
		"guest_owes": guest_owes,
		# of a stay its virtual card paid: the guest's own money outside Kamra's bills that goes back to them, the card
		# charged, until the desk records it was given back - nothing gives it back by itself (_paid_outside, HR-553b)
		"outside_back": money.get("outside_back"),
	}


def _their_own(res, owes: float, money: dict) -> float:
	"""Of a stay in house whose platform's virtual card did not go through, what its guest owes of their own: what its bills owe
	(`owes`) beyond the card, less what their money outside Kamra's bills, or their mates', reaches to pay (`caja_guest` of
	_paid_outside), as the check-out collects it. With 60 of 100 there the page said they owed nothing (106C)."""
	if res.get("status") != "Checked In":
		return 0.0
	return max(0.0, round(owes - card_due(res.get("name")) - flt(money.get("caja_guest")), 2))


def platform_payment_key(reservation: str) -> str:
	"""The idempotency key of the OTA Prepaid line check-in puts on a
	platform-collected booking's folio (post_platform_payment)."""
	return f"ota-collect:{reservation}"


def _platform_took(res) -> float:
	"""What the platform collected for a booking: the total it sold. The
	booking's own total may hold more since (the tax of a guest's document
	declared at the hotel, nights the hotel added), and the guest owes that
	part here. A booking Kamra priced itself (no total came with it, or its
	nights were typed by hand) has no other total than its own, less the tax
	that document put on it (_own_total). Never what its total holds of the
	extra guest or the levy of a night the hotel added
	(Reservation.on_top_of_hotel_nights): the platform sold no such night.
	A total rebuilt from the nights (a tax added at the hotel) holds none."""
	own, sold = _own_total(res), _platform_total_sold(res)
	if not flt(res.get("tax_amount")) and hasattr(res, "on_top_of_hotel_nights"):
		own = round(own - res.on_top_of_hotel_nights(), 2)
	return own if sold is None else min(own, sold)


# a booking's "Advance paid" is what the platform took while the hotel took nothing
PAID_AT_BOOKING_STATUSES = ("Confirmed", "Checked In", "Checked Out")
PAID_AT_BOOKING_MAX = 500  # names per call: a page asks 25, the CSV goes in batches


def _platform_paid_at_booking(row) -> bool:
	return (not flt(row.get("advance_paid")) and row.get("ota_collect") == PLATFORM
	        and row.get("status") in PAID_AT_BOOKING_STATUSES)


def paid_at_booking(res) -> float:
	"""A booking's "Advance paid" as the reservations list and the registration
	card show it: what the hotel took (advance_paid); or, for one the platform
	collects, confirmed, in house or out and with nothing taken here, what the
	platform collected (_platform_took): never the tax of a guest's document
	added at the hotel, nor nights the hotel added."""
	if _platform_paid_at_booking(res):
		return round(_platform_took(res), 2)
	return flt(res.get("advance_paid"))


@frappe.whitelist()
@require_perm("Reservation", "read")
@reads_only
def paid_at_booking_of(names) -> dict:
	"""paid_at_booking for each of these bookings the user may read ({name:
	amount}); one the user may not read is left out. Up to PAID_AT_BOOKING_MAX."""
	names = frappe.parse_json(names) if isinstance(names, str) else names
	if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
		frappe.throw(frappe._("names must be a list of reservation names."), frappe.ValidationError)
	if len(names) > PAID_AT_BOOKING_MAX:
		frappe.throw(frappe._("At most {0} reservations at a time.").format(PAID_AT_BOOKING_MAX), frappe.ValidationError)
	if not names:
		return {}
	rows = frappe.get_list("Reservation", filters={"name": ["in", names]},
	                       fields=["name", "advance_paid", "ota_collect", "status"],
	                       limit_page_length=len(names))
	return {r.name: paid_at_booking(frappe.get_doc("Reservation", r.name))
	        if _platform_paid_at_booking(r) else flt(r.advance_paid) for r in rows}


def _platform_total_sold(res) -> float | None:
	"""The total the platform last sent for a booking, in the hotel's currency;
	None when none was kept."""
	from kamra.channel_manager import sent_by_platform
	sent = sent_by_platform(res)
	if flt(sent.get("total")) and sent.get("currency") in (
			"", None, frappe.get_cached_value("Property", res.property, "currency")):
		return flt(sent["total"])
	return None


def _nets_commission(res) -> bool:
	"""Whether the platform's card for this booking brings the price less the
	commission (NET_CARD)."""
	from kamra.channel_manager import canonical_channel
	return canonical_channel(res.get("channel")) in NET_CARD


def _card_fee(res) -> float:
	"""The commission the platform kept before it sent the card (NET_CARD): the
	booking's own, in proportion to what the card pays for (_card_pays). When
	what was charged to the card is that within NET_CARD_BAND of the price, the
	card is charged whole and the commission is the rest (_card_whole). When the
	guest pays the hotel and paid the platform its commission (platform_keeps),
	that one, and its part of the fee once the stay ended. 0 for any other
	booking, or with no commission on it."""
	if platform_keeps(res):
		price = _card_gross(res)
		if price <= _CENT:
			return 0.0
		part = 1.0
		if res.status in ENDED:
			part = min(1.0, _fee_sold(res) / price)
		return round(max(0.0, min(flt(res.commission_amount), price)) * part, 2)
	if res.get("ota_collect") != VIRTUAL_CARD or not _nets_commission(res):
		return 0.0
	gross = _card_pays(res)
	if gross <= _CENT or flt(res.get("commission_amount")) <= _CENT:
		return 0.0
	# sold in another currency: the commission is of all the card pays for
	sold = _platform_total_sold(res) or _card_gross(res)
	fee = round(min(gross, gross * flt(res.commission_amount) / sold), 2)
	whole = _card_whole(res, round(gross - fee, 2), round(gross * NET_CARD_BAND, 2) + _CENT)
	return fee if whole is None else max(0.0, round(gross - whole, 2))


def kept_off_the_bill(res) -> float:
	"""What the guest of a booking paid the platform (platform_keeps) that its bill
	does not say yet: the line of it comes with the check-in, or with the fee of a
	stay that ended (adjust_platform_payment). 0 for any other booking."""
	if not platform_keeps(res) or platform_payment_lines(res.name):
		return 0.0
	return _card_fee(res)


def _card_whole(res, expected: float, band: float) -> float | None:
	"""What the card had brought when it was charged whole: the first charge
	that left it within `band` of `expected`, or the next ones while they leave
	it nearer. None while it was not. What comes after does not move it: money
	given back to the card is not more commission, nor is an extra paid with it
	less. One given back whole and charged again starts over, and one typed
	for more and put right (what went back to it for no allowance leaves it
	nearer) had brought only what stayed. For a stay whose nights the platform
	changed since, what was charged for the others is not all of it (nights_charged)."""
	left, back, whole = _card_moves(res, _guest_payments(res), expected, band)
	if whole is not None and back > _CENT:
		stayed = round(left + min(back, _allowances(res)), 2)
		if abs(expected - stayed) < abs(expected - whole) - _CENT:
			return stayed
	return whole


def _card_moves(res, pays, expected: float = 0.0, band: float = 0.0) -> tuple[float, float, float | None]:
	"""(what the card holds, what went back to it, _card_whole) after these
	payments, since it was last charged from 0: given back whole, nothing went back."""
	from kamra.channel_manager import sent_by_platform
	sent = sent_by_platform(res)
	was = sent.get(NIGHTS_CHARGED) or {}
	now = _nights_sold(sent) if was else None
	cards, left, back, whole = set(), 0.0, 0.0, None
	for p, part in zip(pays, paid_by_the_guest(res, pays), strict=True):
		if part.card > 0:
			if left <= _CENT:
				whole, back = None, 0.0
			cards.add(p.name)
			left = round(left + part.card, 2)
			off = abs(expected - left)
			if off <= band and (whole is None or (not back and off < abs(expected - whole))) \
					and was.get(p.name) in (None, now):
				whole = left
		elif flt(p.amount) < 0 and p.refund_of in cards:
			left, back = round(left + flt(p.amount), 2), round(back - flt(p.amount), 2)
	return left, back if left > _CENT else 0.0, whole


def _nights_sold(sent: dict) -> int:
	from frappe.utils import date_diff
	return date_diff(sent["check_out"], sent["check_in"])


def nights_charged(res, sent: dict) -> dict:
	"""What `sent` (channel_manager._sent), a platform's change, is kept with for a
	card that comes without the commission (NET_CARD): {payment: nights the
	platform had sold when it was charged}. In a long stay a night is within
	NET_CARD_BAND, and the bill alone cannot tell it from what the card brings of less."""
	from kamra.channel_manager import sent_by_platform
	had = sent_by_platform(res)
	if not had or not _nets_commission(res):
		return {}
	was = had.get(NIGHTS_CHARGED) or {}
	if was or _nights_sold(had) != _nights_sold(sent):
		was = {p.name: was.get(p.name, _nights_sold(had))
		       for p in _guest_payments(res) if is_virtual_card_payment(p) and flt(p.amount) > 0}
	return {NIGHTS_CHARGED: was} if was else {}


def _card_pays(res) -> float:
	"""_card_gross. For a booking that ended, no more than its part of what is
	charged for not coming (_fee_sold)."""
	gross = _card_gross(res)
	if res.status not in ENDED or not (res.get("ota_collect") == VIRTUAL_CARD or _nets_commission(res)):
		return gross
	return min(gross, _fee_sold(res))


def _fee_sold(res) -> float:
	"""What the guest's bills charge for a booking that ended, before any allowance
	and without the tax the guest's document put on it: the platform never sold
	that. The fee the platform itself said (FEE_SENT) is its own, all of it. What the guest
	paid here beyond the fee and the desk kept as a forfeited deposit (folio.NO_SHOW_FORFEIT)
	is the guest's own money kept, never the card's: the platform did not sell it (HR-539b)."""
	fee, typed = _billed(res)
	if typed:
		typed -= _forfeited(res)
	return round(_untaxed_share(res) * (fee + typed), 2)


def _forfeited(res) -> float:
	"""What the guest's bills of a booking keep of the guest's own money as a forfeited deposit
	(folio.settle_no_show_credit: «Keep as forfeited deposit»), with its tax."""
	from kamra.folio import NO_SHOW_FORFEIT, NOT_VOIDED
	return flt(frappe.db.sql(
		"""SELECT COALESCE(SUM(fc.total), 0) FROM `tabFolio Charge` fc JOIN `tabFolio` f ON f.name = fc.parent
		   WHERE f.reservation = %s AND f.folio_type = 'Guest' AND fc.auto_posted = 0
		     AND fc.description = %s AND """ + NOT_VOIDED, (res.name, NO_SHOW_FORFEIT))[0][0])


def _untaxed_share(res) -> float:
	"""What of a fee is not the tax the guest's document put on it (_fee_sold)."""
	from kamra.channel_manager import sent_by_platform
	said, total = flt(sent_by_platform(res).get(FEE_SENT)), flt(res.amount_after_tax)
	by_platform = said and abs(said - flt(res.cancellation_fee)) <= _CENT
	return _own_total(res) / total if total and not by_platform else 1.0


def _billed(res) -> tuple[float, float]:
	"""(the fee, what the desk typed) on the guest's bills of a booking that ended,
	before any allowance. Typed: an extra, or an advance the guest forfeited."""
	load = frappe.flags.get(ONE_LOAD)
	fee, typed = load.billed[res.name] if load and res.name in load.billed else _billed_of([res.name])[res.name]
	flags = res.get("flags") or {}
	return flt(flags.get(FEE_TO_COME)) + flt(fee), 0.0 if flags.get(FEE_ONLY) else flt(typed)


def _billed_of(names) -> dict:
	"""{stay: (the fee, what the desk typed)} of these stays, read at once (_billed, before its flags)."""
	from kamra.folio import NOT_VOIDED
	out = dict.fromkeys(names, (0.0, 0.0))
	for name, fee, typed in frappe.db.sql(
			"""SELECT f.reservation, COALESCE(SUM(IF(fc.auto_posted = 1, fc.total, 0)), 0),
			          COALESCE(SUM(IF(fc.auto_posted = 1, 0, fc.total)), 0)
			   FROM `tabFolio Charge` fc JOIN `tabFolio` f ON f.name = fc.parent
			   WHERE f.reservation IN %s AND f.folio_type = 'Guest' AND fc.charge_type != 'Allowance'
			     AND """ + NOT_VOIDED + """
			   GROUP BY f.reservation""", (tuple(names),)):
		out[name] = (fee, typed)
	return out


def _fee_line(res, balance: float) -> float:
	"""What the commission pays of the fee of a booking that ended, on a card that
	comes without it (NET_CARD), with the bill at `balance` before it: _card_fee, no
	more than what is left of what the platform pays for. What is over on the card
	goes back to it, and what the guest paid here beyond their own part (their tax, the
	extras) is theirs: neither pays any of that. 0 while nothing is charged to the card."""
	pays = _guest_payments(res)
	card = _kept_of(pays, _cards_payments(res, pays))
	if card <= _CENT:
		return 0.0
	fee, typed = _billed(res)
	own = fee + typed - min(_card_gross(res), round(_untaxed_share(res) * fee, 2))
	here = sum(flt(p.amount) for p in pays if not _is_platform_key(p.idempotency_key, res.name)) - card
	left = flt(balance) + max(0.0, card - _card_holds(res)) + max(0.0, here - own)
	return min(_card_fee(res), max(0.0, round(left, 2)))


def _card_holds(res) -> float:
	"""What the platform's virtual card brings: what it pays for (_card_pays)
	less the commission the platform kept (_card_fee)."""
	return round(_card_pays(res) - _card_fee(res), 2)


def _card_gross(res) -> float:
	"""What the platform's virtual card pays for: what the platform took
	(_platform_took) and, for a guest who left before the nights it sold were
	over, the early departure charge that stands for them
	(checkout.apply_early_departure): the platform sold those nights, the
	guest paid them there. Never more than the platform sold. When the
	nights the hotel added come off instead, the stay keeps every night of
	the platform's (early_departure_plan) and that charge is the guest's."""
	took = _platform_took(res)
	if not res.get("booked_check_out_date") or not res.get("name"):
		return took
	from frappe.utils import add_days, date_diff

	from kamra.channel_manager import _sent_before
	from kamra.folio import NOT_VOIDED
	was = _sent_before(res)
	sold_until = max(getdate(was["check_out"]), getdate(add_days(
		res.check_in_date, max(1, date_diff(was["check_out"], was["check_in"])))))
	if getdate(res.check_out_date) >= sold_until:
		return took
	early = _early_sold(res, NOT_VOIDED)
	sold = _platform_total_sold(res)
	return round(took + early if sold is None else min(took + early, max(took, sold)), 2)


def _early_sold(res, not_voided: str) -> float:
	"""The early departure charge of a stay (checkout.apply_early_departure) as
	the platform sold the nights it stands for: without the tax the guest's
	document put on it over the one those nights are quoted at, as
	_document_tax leaves it off the nights. The platform never sold that tax,
	the guest owes it here: counted, a resident's card was asked it once more
	at check-out, over a bill already paid, and the stay could not check out."""
	rows = frappe.db.sql(
		"""SELECT fc.amount, fc.gst_rate, fc.total FROM `tabFolio Charge` fc
		   WHERE fc.reservation = %s AND fc.charge_type = 'Early Departure' AND """ + not_voided,
		res.name, as_dict=True)
	total = sum(flt(r.total) for r in rows)
	from kamra.localization import asks_residence, pack_for
	if not rows or not asks_residence(pack_for(res.property)):
		return total
	from kamra.pricing import room_gst_rate
	rt = _room_type(res.room_type)
	tax = Decimal(0)
	for r in rows:
		amount = Decimal(str(flt(r.amount)))
		tax += amount * (Decimal(str(flt(r.gst_rate))) - Decimal(str(room_gst_rate(res.property, rt, amount)))) / 100
	return round(total - max(0.0, float(tax.quantize(Decimal("0.01"), ROUND_HALF_UP))), 2)


def _own_total(res) -> float:
	"""The booking's total without the tax added at the hotel."""
	if not flt(res.tax_amount):
		return flt(res.amount_after_tax)
	if cint(res.get("auto_price")) or any(flt(r.get("hand_price")) > 0 for r in res.get("night_rates") or []):
		return round(flt(res.amount_after_tax) - _document_tax(res), 2)
	rows = res.stay_night_rows()
	if not rows:
		return flt(res.amount_after_tax)
	from kamra.api import _platform_total
	return _platform_total(res, rows)


def _document_tax(res) -> float:
	"""The tax the guest's document put on the nights of a booking Kamra priced:
	what each one bills (its room less the voucher, and its extra guests) at its
	tax over the one it is quoted at. 0 where the country does not tax by the
	document (localization.asks_residence): there the quoted tax is in the price."""
	from kamra.localization import asks_residence, pack_for
	rows = res.held_night_rows()
	if not rows or not asks_residence(pack_for(res.property)):
		return 0.0
	from kamra.folio import _voucher_share
	from kamra.pricing import room_gst_rate
	rt = _room_type(res.room_type)
	extra, left = Decimal(str(flt(res.get("over_capacity_charge")))), Decimal(str(1 - _voucher_share(res)))
	rooms = extras = Decimal(0)
	for r in rows:
		rate = Decimal(str(flt(r.rate)))
		more = (Decimal(str(flt(r.gst_rate))) - Decimal(str(room_gst_rate(res.property, rt, rate)))) / 100
		rooms, extras = rooms + rate * left * more, extras + extra * more
	cent = Decimal("0.01")
	return max(0.0, float(rooms.quantize(cent, ROUND_HALF_UP) + extras.quantize(cent, ROUND_HALF_UP)))


def platform_nights_until(res) -> date:
	"""The check-out the platform collected for: the nights from it on are the
	hotel's own, added and charged here. The booking's own check-out when there
	are none, or when the platform's line on the bill pays for them too (a sale
	from before what the platform sent was kept, longer before its check-in)."""
	from frappe.utils import add_days, date_diff

	from kamra.channel_manager import _sent_before
	from kamra.folio import _nightly_gst, _nightly_room_rate
	out = getdate(res.check_out_date)
	was = _sent_before(res)
	# a stay the hotel moved keeps as many nights of the platform's
	sold = max(getdate(was["check_out"]),
	           getdate(add_days(res.check_in_date, max(1, date_diff(was["check_out"], was["check_in"])))))
	if sold >= out:
		return out
	added = 0.0
	for i in range(date_diff(out, sold)):
		night = getdate(add_days(sold, i))
		added += flt(_nightly_room_rate(res, night)) * (1 + flt(_nightly_gst(res, night)) / 100)
	took = sum(flt(r.amount) for r in platform_payment_lines(res.name))
	return sold if took <= flt(res.amount_after_tax) - added + 0.05 else out


def hotel_nights_due(res) -> float:
	"""What the nights the hotel added to a stay its platform's virtual card pays cost on its bills, to come or in
	house: a sale of the hotel's own, the guest's to pay. With the card charged outside Kamra's bills («Sí»), that
	charge pays what the platform sold (and the tax the guest's document put on it, D-HR-153), never these nights
	(D-HR-181): the check-out, the page, «Pago» and «Hoy» ask the guest for them. The nights from where the platform's
	sale ends (as many nights as it sold from the check-in, or up to its check-out: platform_nights_until, _card_gross)
	to the stay's check-out, each as the bill charges it: its room and its tax (that of the guest's document too), the
	extra guest and a levy. Without the total the platform sold kept (_platform_total_sold), the card's part is the
	booking's own total (_platform_took), those nights' room at the tax they are quoted at included: then only what they
	bring beyond it, or the guest would be asked that room on top of the card. 0 for any other stay."""
	if res.get("ota_collect") != VIRTUAL_CARD or res.get("status") in ENDED or not res.get("name"):
		return 0.0
	doc = res if isinstance(res, Document) else _reservation(res.name)
	from frappe.utils import add_days, date_diff

	from kamra.channel_manager import _sent_before
	from kamra.pricing import levy_is_percent, room_gst_rate
	was = _sent_before(doc)
	sold = max(getdate(was["check_out"]),
	           getdate(add_days(doc.check_in_date, max(1, date_diff(was["check_out"], was["check_in"])))))
	rows = doc.stay_night_rows()
	added = [r for r in rows if getdate(r.stay_date) >= sold]
	if not added:
		return 0.0
	left = doc._voucher_left(rows, doc.discount_amount)
	money = sum(sum(doc._night_money(r, left=left)) for r in added)
	if not levy_is_percent(frappe.get_cached_doc("Property", doc.property)):  # a city tax per night: theirs too
		gst = rows[0].gst_rate
		money += sum(doc._fixed_levy_money(len(rows), gst)) - sum(doc._fixed_levy_money(len(rows) - len(added), gst))
	if _platform_total_sold(doc) is None:
		rt = _room_type(doc.room_type)
		money -= sum(flt(r.rate) * left * (1 + float(room_gst_rate(doc.property, rt, Decimal(str(flt(r.rate))))) / 100)
		             for r in added)
	return max(0.0, doc._money_digits(money))


def charged_apart_due(res) -> float:
	"""What a stay its platform's virtual card pays costs on its bills beyond what the platform sold, other than the
	nights the hotel added (hotel_nights_due): what the hotel charges apart (folio.beyond_total), the cleaning fee and
	the pets (folio.stay_fees_money) and the agreed extra guest of the nights the platform sold, each with its tax
	(that of the guest's document too). A sale of the hotel's own, the guest's to pay as any other: with the card charged
	outside Kamra's bills («Sí»), that charge pays what the platform sold (and the tax the guest's document put on it,
	D-HR-153), never these (review 68: the check-out asked nobody for them). The extra guest of the nights the hotel
	added is that of hotel_nights_due, and the pets are charged once for the whole stay: neither is counted twice. 0 for
	any other stay, and for one with none of them."""
	if res.get("ota_collect") != VIRTUAL_CARD or res.get("status") in ENDED or not res.get("name"):
		return 0.0
	from kamra.folio import _charged_apart, stay_fees_money
	doc = res if isinstance(res, Document) else _reservation(res.name)
	if not _charged_apart(doc):
		return 0.0
	money = stay_fees_money(doc)
	if flt(doc.get("over_capacity_charge")) > 0:
		from frappe.utils import add_days, date_diff

		from kamra.channel_manager import _sent_before
		from kamra.folio import _over_cap_tax_included
		from kamra.pricing import over_capacity_net
		was = _sent_before(doc)
		sold = max(getdate(was["check_out"]),
		           getdate(add_days(doc.check_in_date, max(1, date_diff(was["check_out"], was["check_in"])))))
		over, included = flt(doc.over_capacity_charge), _over_cap_tax_included(doc)
		for r in doc.stay_night_rows():
			if getdate(r.stay_date) < sold:  # as Reservation._night_parts bills it
				gst = flt(r.gst_rate)
				money += flt(over_capacity_net(doc.property, over, gst, included)) * (1 + gst / 100)
	return max(0.0, doc._money_digits(money))


def hotel_sales_due(res) -> float:
	"""What the hotel sold of a stay its platform's virtual card pays, beyond the platform's sale: the nights it added
	(hotel_nights_due, D-HR-181), the early departure charge that stands for those of them it took off
	(early_hotel_charge) and what it charges apart (charged_apart_due), on its bills. The guest's to pay: the card's
	charge outside Kamra's bills («Sí») never pays it. The page, «Pago», «Hoy» (_typed_left) and the check-out (the
	app's) read this one figure."""
	return round(hotel_nights_due(res) + early_hotel_charge(res) + charged_apart_due(res), 2)


def _left_early_from_the_hotels_nights(res):
	"""The Reservation of a stay its platform's virtual card pays, to come or in house, that left before its booked
	check-out keeping every night the platform sold (early_departure_plan): only nights the hotel added came off.
	None for any other."""
	if res.get("ota_collect") != VIRTUAL_CARD or res.get("status") in ENDED or not res.get("name"):
		return None
	doc = res if isinstance(res, Document) else _reservation(res.name)
	if not doc.get("booked_check_out_date") or getdate(doc.booked_check_out_date) <= getdate(doc.check_out_date):
		return None
	from frappe.utils import add_days, date_diff

	from kamra.channel_manager import _sent_before
	was = _sent_before(doc)
	sold = max(getdate(was["check_out"]),
	           getdate(add_days(doc.check_in_date, max(1, date_diff(was["check_out"], was["check_in"])))))
	return doc if getdate(doc.check_out_date) >= sold else None


def early_hotel_charge(res) -> float:
	"""The early departure charge of a stay its platform's virtual card pays when it stands for nights the hotel added
	(the stay kept every night the platform sold, _card_gross): a sale of the hotel's own, as those nights were, the
	guest's to pay with its tax. Counted for the card's charge outside Kamra's bills («Sí»), nobody asked it (L68-d2-1).
	0 for any other stay."""
	doc = _left_early_from_the_hotels_nights(res)
	if doc is None:
		return 0.0
	from kamra.folio import NOT_VOIDED
	total = frappe.db.sql(
		"""SELECT COALESCE(SUM(fc.total), 0) FROM `tabFolio Charge` fc
		   WHERE fc.reservation = %s AND fc.charge_type = 'Early Departure' AND """ + NOT_VOIDED, doc.name)[0][0]
	return max(0.0, doc._money_digits(flt(total)))


def keep_platform_nights(res, check_in: str, check_out: str) -> None:
	"""Refuse new dates that take off nights the platform collected from a guest
	in house: check-out would ask the hotel to give that money back. A guest who
	leaves before that is checked out, which frees the room with nothing to give
	back (checkout.early_departure_plan)."""
	if res.status != "Checked In" or res.get("ota_collect") not in PAID_TO_PLATFORM:
		return
	until = min(platform_nights_until(res), getdate(res.check_out_date))
	if getdate(check_out) >= until and getdate(check_in) <= getdate(res.check_in_date):
		return
	frappe.throw(" ".join((
		frappe._("{0} collected this stay: the platform makes any refund, not the hotel.").format(
			res.get("channel") or frappe._("The OTA")),
		frappe._("To free the room of a guest who leaves early, use Check out."))),
		title=frappe._("Leaving early"))


# the key of a payment charged to the platform's virtual card: check-out's
# collect line for what the platform sold, or a payment the desk recorded as the
# card's (the bill, the booking's deposit, the room's panel). The card's,
# whatever the mode; a payment without it is the guest's (paid_by_the_guest)
VIRTUAL_CARD_KEY = "virtual-card:"
# Reservation: what the hotel has of the guest for the same nights the platform collects (party_back)
SAME_MONEY = "ota_same_money"
NIGHTS_CHARGED = "nights_charged"  # in Reservation.ota_sent (nights_charged)
FEE_TO_COME = "fee_to_come"  # in a booking's flags: what marking it a no-show will change its bill by (after_no_show)
FEE_ONLY = "fee_only"  # in a booking's flags: what the desk typed on its bills is left out of what its card pays (card_first)
FEE_PAID = ":fee-"  # in the key of an OTA Prepaid line: the fee a platform that collects itself paid (platform_pays_fee)
FEE_SENT = "fee"  # in Reservation.ota_sent: the cancellation fee the platform said, as charged (api._do_cancel)


def is_virtual_card_payment(p) -> bool:
	return str(p.get("idempotency_key") or "").startswith(VIRTUAL_CARD_KEY)


def paid_by_the_guest(res, payments) -> list:
	"""The payments of a stay without what was charged to the platform's virtual
	card, as {mode, amount, payment_kind, card} (`card`: the part of it that is
	the card's). A payment is the card's when it carries the card's mark
	(is_virtual_card_payment): check-out's collect line, or a payment the desk
	recorded as charged to the virtual card (the bill, the booking's deposit,
	the room's panel). Any other, by whatever mode, is the guest's."""
	holds = _card_gross(res) if res.get("ota_collect") == VIRTUAL_CARD else 0.0
	out = []
	for p in payments:
		card = flt(p.amount) if holds and is_virtual_card_payment(p) and flt(p.amount) > 0 else 0.0
		out.append(frappe._dict(mode=p.mode, amount=round(flt(p.amount) - card, 2),
		                        payment_kind=p.payment_kind, card=card))
	return out


def card_paid_over(res, payments) -> float:
	"""What was charged to the virtual card (paid_by_the_guest), less what went
	back to it, beyond what the card pays for (_card_holds): money of the card's
	to give back to it, not to the guest."""
	if res.get("ota_collect") != VIRTUAL_CARD:
		return 0.0
	return max(0.0, round(_card_net(res, payments) - _card_holds(res), 2))


def card_over(res, pays) -> float:
	"""card_paid_over by the one rule of whose each payment is (_cards_payments): with none
	marked, what was charged to the card at the desk without its mark beyond what it pays
	for is the card's too."""
	if res.get("ota_collect") != VIRTUAL_CARD:
		return 0.0
	if any(flt(p.amount) > 0 and is_virtual_card_payment(p) for p in pays):
		return card_paid_over(res, pays)
	return max(0.0, round(_kept_of(pays, _cards_payments(res, pays)) - _card_holds(res), 2))


def held_of_the_board(balances: dict, shown: dict) -> dict:
	"""_with_held of the stays of the Today board (`balances`, api._stay_balances' rows; `shown`, the same by
	paid_outside_shown) that may have something to give back: in a group, in credit, paid beyond their price, with money of
	the guest's own or outside Kamra's bills, or whose virtual card's stay has any payment. The rest, most of a full hotel,
	are not worked out again."""
	groups = {r.name: r.group_booking or r.ota_collect == VIRTUAL_CARD and flt(balances[r.name].get("paid")) > _CENT
	          for r in frappe.get_all("Reservation", filters={"name": ("in", list(balances))},
	                                  fields=["name", "group_booking", "ota_collect"])} if balances else {}
	return _with_held({n: m for n, m in balances.items() if not m.get("unknown") and (
		groups.get(n) or flt(m.get("due")) < -_CENT or flt(m.get("guest_back")) > _CENT
		or any(shown[n].get(k) for k in ("outside", "outside_back"))
		or flt(m.get("total")) + flt(m.get("for_others")) - flt(m.get("paid")) - flt(m.get("covered")) < -_CENT)})


def goes_back(held: dict) -> dict:
	"""{booking: what goes back to its guest}, for the badge of the Today board, which said "Paid": what the list of what is
	to give back tells of it (_lines_of of `held`, held_of_the_board), the one account its page and its check-out are read
	from too. Worked out apart, by who collects it, it kept quiet the guest's own money once the virtual card was charged in
	Caja Mayor, and what the group's bill has over (95B). Not what goes back to the platform's card."""
	rows = frappe.get_all("Reservation", filters={"name": ("in", list(held))}, fields=[
		"name", "status", "ota_collect", "check_in_date", "ota_charge_from", CARD_DECLINED_ON]) if held else []
	if not rows:
		return {}
	told = [x for lines in _lines_of(rows, held, getdate()).values() for x in lines if x[1] == "refund"]
	shared = _group_bills(f for _r, _state, _amount, f in told if f and f != OUTSIDE)
	out: dict = {}
	for r, _state, amount, folio in told:
		if folio == OUTSIDE:
			left = {} if held[r.name].get("outside_back") else held[r.name].get("outside_left") or {}
			if left.get("card"):
				continue
		elif r.ota_collect == VIRTUAL_CARD and folio not in shared and not (_gone_parts(r, held[r.name]) or refund_parts(r, amount)):
			continue
		out[r.name] = round(out.get(r.name, 0.0) + amount, 2)
	return out


def _group_bills(folios) -> set:
	"""Which of these bills are a group's own: nothing on them is the virtual card's."""
	names = {f for f in folios if f}
	return set(frappe.get_all("Folio", filters={"name": ("in", list(names)), "folio_type": "Group"}, pluck="name")) \
		if names else set()


def guests_owe(money: dict) -> dict:
	"""{booking: api._stay_balances' row} with the `due` of each what its guest owes:
	what is over on the platform's virtual card pays nothing of it (over_on_card)."""
	out = dict(money)
	for res in frappe.get_all("Reservation", filters={
			"name": ("in", list(money) or [""]), "ota_collect": VIRTUAL_CARD}, fields=["name", "status", "ota_collect"]):
		over, owes = over_on_card(res, money[res.name])
		if over:
			out[res.name] = {**money[res.name], "due": owes}
	return out


def with_what_goes_back(money: dict, balances: dict, held: dict) -> dict:
	"""`money` (guests_owe's) with, in `due`, below 0, what goes back of a stay to come that its balance
	(`balances`, api._stay_balances' rows, which stop at 0; `held`, held_of_the_board) does not say: it was paid on
	Kamra's bills and its price went down since. The figure of its page, of the list of what is to give back and of its check-out
	(_with_held, 73C); in house its bill says it already. Of a stay the platform, or its card, pays, only what its guest
	paid here and no longer owes (party_back)."""
	theirs = {n: x for n, m in money.items() if (x := flt(m.get("guest_back"))) > _CENT}
	if mains := frappe.get_all("Group Booking", filters={"master_reservation": ("in", list(theirs))},
	                           pluck="master_reservation") if theirs else []:
		# the main room of a group: all its page says goes back, with what the group's money and Caja Mayor leave over too
		theirs |= {n: round(sum(flt(x) for _f, x in m["over"]), 2)
		           for n in mains if "over" in (m := held.get(n) or {})}
	money = {n: {**m, "due": round(min(0.0, flt(m.get("due"))) - x, 2)} if (x := theirs.get(n, 0.0)) > _CENT
	         and flt(m.get("due")) > -x + _CENT and flt(m.get("due")) <= _CENT and not m.get("unknown") else m
	         for n, m in money.items()}
	may = [n for n, m in balances.items() if n in held and not m.get("unknown") and flt(money[n].get("due")) <= _CENT and (
		(m.get("source") == "group" and flt(m.get("paid")) > _CENT) or (m.get("source") == "booking" and flt(
			m.get("total")) + flt(m.get("for_others")) - flt(m.get("paid")) - flt(m.get("covered")) < -_CENT))]
	rows = frappe.get_all("Reservation", filters={"name": ("in", may), "status": ("in", _TO_COME)},
	                      fields=["name", "status", "ota_collect"]) if may else []
	rows = [r for r in rows if r.ota_collect not in (VIRTUAL_CARD, PLATFORM)]
	if not rows:
		return money
	out = dict(money)
	# only what its own bill has over: with money over on the group's bill, «Hoy» says what it did
	shared = frappe.get_all("Folio", filters={"folio_type": "Group", "name": ("in", [
		f for r in rows for f, _x in held[r.name].get("over") or () if f] or [""])}, pluck="name")
	rows = [r for r in rows if not any(f in shared for f, _x in held[r.name].get("over") or ())]
	for r in rows:
		if (due := _due(r.status, held[r.name])) < -_CENT:
			out[r.name] = {**money[r.name], "due": round(flt(money[r.name].get("due")) + due, 2)}
	return out


def _cards_payments(res, pays) -> set:
	"""Whose each payment of a stay is, for what the desk and the guest are told of it: the
	names of the ones charged to the platform's virtual card. The ones marked as the card's;
	with none marked, one by a card at the desk of just what that card brings, to the cent:
	for the stay, as it was sold when it was taken or as it is now, or, with none of those,
	for what it pays of a fee. Every other is the guest's: cash, a transfer, a payment link,
	their own card, and what is over on their group's bill."""
	if res.get("ota_collect") != VIRTUAL_CARD:
		return set()
	if marked := {p.name for p in pays if flt(p.amount) > 0 and is_virtual_card_payment(p)}:
		return marked
	if not (by_card := _by_desk_card(res, pays)):
		return set()
	whole = _reservation(res.name)
	whole.status = OPEN[0]  # what it brought before the booking ended; never saved
	now, fee = [_card_holds(whole)], [_card_holds(res)]
	for brings in (lambda p: _brought_then(whole, p), lambda p: now, lambda p: fee):
		for p in by_card:
			if any(abs(flt(p.amount) - x) <= _CENT for x in brings(p)):
				return {p.name}
	return set()


def _brought_then(res, p) -> list:
	"""What the platform's virtual card brought for a stay when payment `p` was taken, when its
	total changed since (the platform sold it for other nights): the total it had then, from its
	history, as it was and without its tax, less the same part of it as commission as now. []
	when it did not change."""
	from kamra.channel_manager import _amount_shown
	# a bill's line has no time of its own: its ledger entry does (guests_advance)
	at = frappe.db.get_value("Folio Ledger Entry", {"source_doctype": "Folio Payment", "source_name": p.name},
	                         "creation", order_by="creation asc")
	was: dict = {}
	for data in frappe.get_all("Version", filters={
			"ref_doctype": "Reservation", "docname": res.name, "creation": (">", at)},
			pluck="data", order_by="creation asc") if at else []:
		for field, old, _new in json.loads(data or "{}").get("changed") or []:
			if field in ("amount_after_tax", "tax_amount"):
				was.setdefault(field, _amount_shown(old))  # the first change since says how it stood
	if "amount_after_tax" not in was:
		return []
	total, tax = was["amount_after_tax"], was.get("tax_amount", flt(res.tax_amount))
	sold = _platform_total_sold(res) or _card_gross(res)
	kept = min(1.0, flt(res.commission_amount) / sold) if sold and _nets_commission(res) else 0.0
	return [round(x - round(x * kept, 2), 2) for x in (total, total - tax)]


def _kept_of(pays, names) -> float:
	"""What the hotel still has of these payments: less what went back of each."""
	back = {}
	for p in pays:
		if flt(p.amount) < 0 and p.refund_of in names:
			back[p.refund_of] = back.get(p.refund_of, 0.0) - flt(p.amount)
	return round(sum(max(0.0, flt(p.amount) - back.get(p.name, 0.0)) for p in pays if p.name in names), 2)


def guests_advance(res) -> dict:
	"""{paid, back} of a cancelled booking, for its cancellation letter: what the guest had
	paid here when it was cancelled, less what they were given back, and how much of it is
	beyond the fee. What a guest paid the platform of the fee (platform_keeps) is paid. What
	was charged to the platform's virtual card (_cards_payments) is not the guest's: it pays
	its part of the fee, and the letter says none of it, gone back to that card or not. Nor
	is more given back than the booking's page says is the guest's (collection): what their
	group still owes, or what was charged to the bill since, comes out of it."""
	fee = flt(res.cancellation_fee)
	if platform_keeps(res):
		fee -= _card_fee(res)
	if res.get("ota_collect") != VIRTUAL_CARD:
		paid = flt(res.advance_paid)
		back = max(0.0, paid - fee)
		if res.get("group_booking") and _others_owe(res.name, res.group_booking) > _CENT:
			from kamra.api import _stay_balance
			money = _stay_balance(res.name)
			if not money.get("unknown"):  # what their group still owes is kept for it (_with_held)
				told = collection(res, money)
				back = min(back, told["guest_refund"] if told else 0.0)
		return {"paid": paid, "back": round(back, 2)}
	pays = _guest_payments(res)
	cards = _cards_payments(res, pays)
	theirs = [p for p in pays if p.name not in cards and p.refund_of not in cards and p.payment_kind != "Security Deposit"
	          and not _is_platform_key(p.idempotency_key, res.name)]
	# a bill's line has no time of its own (its `creation` is the bill's): its ledger entry does
	since = set(frappe.get_all("Folio Ledger Entry", filters={
		"source_doctype": "Folio Payment", "source_name": ("in", [p.name for p in theirs if flt(p.amount) > 0] or [""]),
		"creation": (">", res.cancelled_on)}, pluck="source_name")) if res.cancelled_on else set()
	mine = max(0.0, round(sum(flt(p.amount) for p in theirs if p.name not in since and p.refund_of not in since), 2))
	# and what they paid outside Kamra's bills (D-HR-172): all of it, what it settled since too
	outside = guests_outside(res)
	mine = round(mine + outside, 2)
	card = _kept_of(pays, cards)
	if card >= _card_holds(res) - _CENT or card_first(res) or outside > _CENT:  # charged, or to charge whole (L59-1)
		back = mine - max(0.0, fee - _card_pays(res))
	else:  # what the card has not paid of the fee comes out of the guest's
		back = mine + card - fee + (_card_fee(res) if card > _CENT else 0.0)
	from kamra.api import _stay_balance
	if told := collection(res, _stay_balance(res.name)):
		back = min(back, told["guest_refund"])
	return {"paid": mine, "back": round(max(0.0, min(back, mine)), 2)}


def over_on_card(res, money: dict) -> tuple[float, float]:
	"""(what goes back to the platform's virtual card, what the guest owes) of a stay
	whose money is `money` (_stay_balances, or _with_held), of which the guest owes a
	part: what was charged to the card beyond what it pays for (card_paid_over) is the
	card's. All of it goes back and pays nothing of theirs, as at check-out; the
	security deposit held may. (0, _due) when nothing is over on the card, or its
	credit is not short of it."""
	due = _due(res.get("status"), money)
	if res.get("ota_collect") != VIRTUAL_CARD or "over" in money \
			or res.get("status") not in (*_TO_COME, "Checked In", *ENDED):
		return 0.0, due
	doc = _reservation(res.get("name"))
	over = card_paid_over(doc, _guest_payments(doc))
	if over <= _CENT or -due >= over - _CENT:
		return 0.0, due
	return over, max(0.0, round(_due(res.get("status"), {**money, "held": 0.0}) + over, 2))


def refund_parts(res, refund: float) -> dict | None:
	"""{card, guest} of what a stay has to give back (`refund`), by whose it is: what was
	charged to the platform's virtual card (_cards_payments) beyond what it pays for goes to
	that card, the rest to the guest. None when all of it is the card's, or the platform
	sent no card."""
	if res.get("ota_collect") != VIRTUAL_CARD or flt(refund) <= _CENT:
		return None
	doc = _reservation(res.get("name"))
	pays = _guest_payments(doc)
	cards = _cards_payments(doc, pays)
	guest = flt(refund) - max(0.0, _kept_of(pays, cards) - _card_holds(doc))
	if cards and doc.status in ENDED and not any(is_virtual_card_payment(p) for p in pays) \
			and not platform_payment_lines(doc.name):
		guest += _card_fee(doc)  # ended before an unmarked one counted: the commission is not on the bill yet (follow_card)
	guest = round(min(flt(refund), guest), 2)
	return {"card": round(flt(refund) - guest, 2), "guest": guest} if guest > _CENT else None


def _gone_parts(res, money: dict) -> dict | None:
	"""refund_parts of one that left with its virtual card charged: what its bill gives back is all its guest's (gone_back)."""
	back = flt(money.get("gone_back"))
	return {"card": 0.0, "guest": back} if back and res.get("ota_collect") == VIRTUAL_CARD else None


def after_no_show(res, change: float, balance: float) -> dict:
	"""{card, credit, owes, card_due, outside, outside_back} (folio.no_show_money) once `res`, still to
	come, is marked a no-show: its bill, at `balance` now, changes by `change` (the fee,
	less the lines of the stay that go with it); `card_due`, what is to charge to the
	virtual card then, when the guest paid with money of their own (card_first), also
	outside Kamra's bills (`outside`, guests_outside: what goes back of it is in
	`credit`, as the page says); `outside_back`, what of that goes back to the guest when the card was charged
	already (HR-553b). Writes nothing."""
	balance = flt(balance) + flt(change)
	if res.get("ota_collect") != VIRTUAL_CARD:
		return {"card": 0.0, "credit": round(max(0.0, -balance), 2), "owes": 0.0, "card_due": 0.0, "outside": 0.0,
		        "outside_back": 0.0}
	ghost = frappe.copy_doc(res)
	ghost.name, ghost.status = res.name, "No Show"
	ghost.flags[FEE_TO_COME] = flt(change)
	line = 0.0
	if _nets_commission(res):  # the line of its commission follows the fee (follow_card)
		balance += sum(flt(p.amount) for p in platform_payment_lines(res.name))
		line = _fee_line(ghost, balance)
		balance -= line
	pays = _guest_payments(ghost)
	card = card_over(ghost, pays)
	outside = guests_outside(res)  # the guest's money outside the bill: as if paid on it (D-HR-172)
	if not card and (guests_own_money(ghost, pays) > _CENT or outside > _CENT):
		balance -= outside
		# the guest paid with money of their own: the card is charged its part of the fee first
		# (card_first), with the commission that follows it, and what the guest paid goes back after (L59-1, L60)
		due = max(0.0, round(_card_holds(ghost) - _card_net(ghost, pays), 2))
		if due > _CENT:
			# the commission that is not on the bill yet: it comes once the card is charged (a part of the card
			# charged already brought its line)
			waits = max(0.0, round(_card_fee(ghost) - line, 2)) if _nets_commission(res) else 0.0
			return {"card": 0.0, "card_due": due, "credit": round(max(0.0, due + waits - balance), 2),
			        "owes": round(max(0.0, balance - due - waits), 2), "outside": outside, "outside_back": 0.0}
		balance += outside
		if outside > _CENT:
			# the card was charged already: what the guest paid outside the bills pays what they owe of the fee, and the
			# rest goes back to them, not by itself (HR-553b); the bill's own credit is still `credit`
			return {"card": 0.0, "card_due": 0.0, "credit": round(max(0.0, -balance), 2), "owes": 0.0,
			        "outside": outside, "outside_back": round(max(0.0, outside - max(0.0, balance)), 2)}
	return {"card": card, "credit": round(max(0.0, -balance - card), 2),
	        "owes": round(max(0.0, balance + card), 2) if card else 0.0, "card_due": 0.0, "outside": 0.0,
	        "outside_back": 0.0}


def _platform_line(res) -> float:
	"""What the OTA Prepaid line holds: what the platform took less the advance
	the guest paid here for the same money. What they owe the hotel and not the
	platform (the tax their document added, the extras on the bill) is paid by
	that advance first. What they paid here of their own and is no longer charged (more guests
	than it sold, that tax, a transfer) was never the platform's money: it is theirs to get back
	(party_back). With any other collector, the commission the platform kept (_card_fee), if it did."""
	if res.get("ota_collect") != PLATFORM:
		return _card_fee(res)
	return round(_platform_took(res) - _same_money(res), 2)


def _same_money(res) -> float:
	"""Of what the hotel took itself, what is the platform's money too: what it had already when the
	platform began to collect (SAME_MONEY), once that paid what the booking owes here, and never more than there is over."""
	return max(0.0, round(min(_paid_here(res), flt(res.get(SAME_MONEY))) - _owed_here(res), 2)) if flt(res.get(SAME_MONEY)) else 0.0


def party_back(names: list) -> dict[str, float]:
	"""{booking: what goes back to its guest of what they paid here and no longer owe}, whatever took it off (more guests than
	the platform sold, the tax of their document, a transfer): all the hotel has over (_over_here) but what it has for the
	same nights the platform collects (SAME_MONEY). With one that collects itself, that is what the hotel had when it began
	to (collector_changed): since then no more is taken here than what is owed here (refuse_platform_money). With its
	virtual card, what the guest paid beyond what they owed here (money_moved). Only of bookings to come or in house that a
	platform collects, itself or with its virtual card, and only those with something."""
	if not names:
		return {}
	from kamra.group_money import main_gives_back
	# read of all at once: few have anything of the guest's, and only of those is the rest read
	paid = frappe.db.sql("""
		SELECT r.name, r.ota_collect, r.status, r.advance_paid, r.group_booking, r.""" + SAME_MONEY + """ AS same, SUM(p.amount) AS paid,
			EXISTS (SELECT 1 FROM `tabGroup Booking` g WHERE g.name = r.group_booking AND g.master_reservation = r.name) AS main,
			SUM(IF(p.idempotency_key LIKE %(card)s OR EXISTS (SELECT 1 FROM `tabFolio Payment` c
				WHERE c.name = p.refund_of AND c.idempotency_key LIKE %(card)s), p.amount, 0)) AS card
		FROM `tabReservation` r
		LEFT JOIN `tabFolio` f ON f.reservation = r.name AND f.folio_type = 'Guest'
		LEFT JOIN `tabFolio Payment` p ON p.parent = f.name AND p.parenttype = 'Folio' AND p.payment_kind != 'Security Deposit'
			AND IFNULL(p.idempotency_key, '') NOT LIKE %(platform)s
		WHERE r.name IN %(names)s AND r.ota_collect IN %(who)s AND r.status IN %(status)s
		GROUP BY r.name""", {"names": tuple(names), "who": tuple(PAID_TO_PLATFORM), "status": (*_TO_COME, "Checked In"),
		                     "card": VIRTUAL_CARD_KEY + "%", "platform": platform_payment_key("") + "%"}, as_dict=True)
	out = {}
	for r in paid:
		most = max(flt(r.paid), flt(r.advance_paid))
		if r.ota_collect == VIRTUAL_CARD or r.status == "Checked In":
			most -= flt(r.card)  # never the guest's
		if r.ota_collect == VIRTUAL_CARD or r.status != "Checked In":
			most -= flt(r.same)  # in house the platform's payment on the bill was made smaller by it, or by less
		if most <= _CENT:
			continue
		res = _reservation(r.name)
		if card_asks(res) or (back := _guests_over(res)) <= _CENT:  # nothing is the guest's before the desk says whose card it was (D-HR-169)
			continue
		if r.main and r.ota_collect == VIRTUAL_CARD:
			# the main room pays first what its group lacks (D-HR-165): only what its check-out gives back, its card charged whole
			back = min(back, main_gives_back(r.group_booking, max(0.0, round(_card_holds(res) - _card_charged(res), 2))))
		if back > _CENT:
			out[r.name] = back
	return out


def _guests_over(res) -> float:
	"""What the hotel has over of a stay the platform collects that is its guest's (party_back). Once the platform's payment
	is on the bill, it was made smaller by the same money already (_over_here)."""
	same = flt(res.get(SAME_MONEY))
	if res.get("ota_collect") == PLATFORM:
		if res.status == "Checked In" and (lines := platform_payment_lines(res.name)):
			# but what its virtual card was charged before it collected itself, which may not be out of that payment
			pays = _guest_payments(res)
			its = {p.name for p in pays if is_virtual_card_payment(p)}
			card = sum(flt(p.amount) for p in pays if p.name in its or p.refund_of in its)
			same = max(0.0, card - max(0.0, _platform_took(res) - sum(flt(x.amount) for x in lines)))
		else:
			same = max(0.0, same - _owed_here(res))  # it pays what is owed here first (_platform_line)
	over = round(_over_here(res) - same, 2)
	if over <= _CENT:
		return 0.0
	# less what they owe on another bill of theirs: a charge the desk split and nobody took off (folio.split_charge)
	apart = frappe.get_all("Folio", filters={"reservation": res.name, "folio_type": "Extra", "balance": (">", 0)}, pluck="balance")
	return max(0.0, round(over - sum(flt(x) for x in apart), 2))


def _taken_over(res) -> float:
	"""over_paid_here, below 0 what is left to take."""
	card = _card_charged(res) if res.get("ota_collect") == VIRTUAL_CARD else 0.0
	return round(_paid_here(res) - card - _owed_here(res), 2)


def _over_here(res) -> float:
	"""What the hotel took itself of a stay the platform collects less what it is owed here: below 0, what is left to take.
	As over_paid_here and, once the platform's payment is on the bill, without the advance that payment was made smaller by."""
	over = _taken_over(res)
	if res.get("ota_collect") == PLATFORM and res.status == "Checked In" and (lines := platform_payment_lines(res.name)):
		over -= max(0.0, _platform_took(res) - sum(flt(x.amount) for x in lines))
	return round(over, 2)


def _keep_same_money(res, amount: float) -> None:
	if abs((amount := max(0.0, round(amount, 2))) - flt(res.get(SAME_MONEY))) > _CENT:
		res.db_set(SAME_MONEY, amount, update_modified=False)


def collector_changed(res, previous) -> None:
	"""Who collects a booking changed (Reservation.on_update): what the hotel has then is for the nights the platform collects
	from now on (HR-496), but what was already its guest's; with its virtual card, what is over. 0 once the hotel collects."""
	if res.get("ota_collect") not in PAID_TO_PLATFORM:
		return _keep_same_money(res, 0.0)
	theirs = _guests_over(previous) if previous.get("ota_collect") in PAID_TO_PLATFORM else 0.0
	_keep_same_money(res, (_paid_here(res) if res.ota_collect == PLATFORM else _taken_over(res)) - theirs)


def money_moved(folio, payment) -> None:
	"""A payment, or what went back of one, was written on a bill (ledger.record_payment_ledger). With the platform's virtual
	card, what the guest pays beyond what they owe here is for the nights that card pays. What goes back is the guest's
	first: no more is kept as that money than what the hotel still has."""
	if folio.folio_type != "Guest" or not folio.reservation or payment.get("payment_kind") == "Security Deposit" \
			or frappe.db.get_value("Reservation", folio.reservation, "ota_collect") not in PAID_TO_PLATFORM \
			or _is_platform_key(payment.get("idempotency_key"), folio.reservation):
		return
	res, amount = frappe.get_doc("Reservation", folio.reservation), flt(payment.get("amount"))
	kept, over = flt(res.get(SAME_MONEY)), _taken_over(res)
	if amount < 0:
		_keep_same_money(res, min(kept, _paid_here(res) if res.ota_collect == PLATFORM else over))
	elif res.ota_collect == VIRTUAL_CARD and not is_virtual_card_payment(payment):
		_keep_same_money(res, kept + max(0.0, over) - max(0.0, over - amount))


def back_now(reservation: str) -> float:
	"""What goes back to the guest now, before the virtual card is charged, of a stay in house whose card did not go
	through (card_declined): what they paid here of their own and no longer owe (party_back).
	The card's part is to claim from the platform, and may never come: the guest does not leave without theirs."""
	res = _reservation(reservation)
	return party_back([reservation]).get(reservation, 0.0) if res.status == "Checked In" and card_declined(res) else 0.0


def _party_back_apart(money: dict) -> dict:
	"""`money` (paid_outside_shown's) with what goes back to the guest (`guest_back`) of a stay whose virtual
	card is still to charge out of what they paid: the card is charged whole and that goes back after, as their money
	outside Kamra's bills does (_paid_outside)."""
	return {n: {**m, "due": round(flt(m.get("due")) + x, 2), "paid": round(flt(m.get("paid")) - x, 2)}
	        if (x := flt(m.get("guest_back"))) > _CENT and m.get("source") != "ota" and not m.get("card_outside")
	        and flt(m.get("due")) > -x + _CENT and card_due(n) > _CENT else m for n, m in money.items()}


def _owed_here(res) -> float:
	"""What a booking the platform collects costs at the hotel, paid or not: the
	tax the guest's document added, nights the hotel added, what its bill charges
	beyond its total (folio.beyond_total) and the extras, also those chosen at
	booking that wait for the bill to open (folio._post_addons)."""
	from kamra.folio import beyond_total, extras_on_bill, waiting_extras
	return max(0.0, flt(res.amount_after_tax) + beyond_total(res) - _platform_took(res)
	           + extras_on_bill(res.name) + waiting_extras(res))


def _paid_here(res) -> float:
	"""What the hotel itself holds of a stay: its guest bills' payments without
	the platform's own lines nor a security deposit, or the advance when there is
	no bill yet."""
	from kamra.api import _guest_folio_sums
	bill = _guest_folio_sums([res.name]).get(res.name)
	if not bill:
		return flt(res.advance_paid)
	held = sum(flt(x) for x in frappe.get_all("Security Deposit", filters={
		"reservation": res.name, "balance": (">", 0)}, pluck="balance"))
	return flt(bill.paid) - held - sum(flt(p.amount) for p in platform_payment_lines(res.name))


def over_paid_here(res) -> float:
	"""What the hotel took for the same nights the platform collects (HR-496),
	without what it charged to the platform's virtual card."""
	return max(0.0, _taken_over(res))


def left_to_take_here(res) -> float:
	"""The most the hotel may still take before arrival on a booking the platform
	collects (HR-496): what it costs here, and nothing of its group's other rooms:
	money here pays this booking's own (_platform_line), never theirs."""
	return max(0.0, round(_owed_here(res) - _paid_here(res), 2))


def refuse_platform_money(reservation: str, amount: float, currency: str | None = None) -> None:
	"""An advance never takes again what the platform already collects (HR-496):
	before arrival, only what is owed at the hotel. `currency` as in
	api.add_folio_payment."""
	from kamra.api import _DEPOSIT_STATUSES
	row = frappe.db.get_value("Reservation", reservation, ["ota_collect", "status"], as_dict=True)
	if not row or row.ota_collect != PLATFORM or row.status not in _DEPOSIT_STATUSES:
		return
	res = frappe.get_doc("Reservation", reservation)
	from kamra.ledger import fx_to_home, home_currency, home_to_fx, payment_rate, round_cents
	left = left_to_take_here(res)
	most = left
	if currency and currency.strip().upper() != home_currency(res.property):
		rate = payment_rate(res.property, currency)["rate"]
		amount = fx_to_home(round_cents(amount), rate)
		# what the screens ask for in that currency rounds up to its cent, and
		# notes have no cents (api._pay_held_booking)
		most = max(left + min(flt(rate), 0.05), fx_to_home(home_to_fx(left, rate), rate))
	if flt(amount) > most + _CENT:
		from kamra.localization import money_text
		said = frappe._("{0} already collects this booking. The hotel only takes the extras and the tax: "
		                "{1} is left to take.").format(
			res.get("channel") or frappe._("The OTA"), money_text(res.property, left))
		if res.get("group_booking"):
			said += " " + frappe._("What another room of the group owes is taken on that room's booking.")
		frappe.throw(said)


def post_platform_payment(res) -> str | None:
	"""R5: at check-in of a booking the platform collected, the room money
	it took goes on the guest folio as an OTA Prepaid payment (_platform_took
	less any advance; when the hotel collects, the commission it kept, _card_fee),
	once - a repeated or redone check-in finds it by its
	idempotency key. Returns the payment line, or None when there is
	nothing to post.

	Written the way a payment link settles (payments.settle_payment_link),
	not through add_folio_payment: no money comes into anyone's till, so
	there is no till entry, no open till to ask for and no cashier PIN,
	and the permission is the check-in's (Reservation check_in_out, which
	the Night Auditor has and add_folio_payment's Folio bill is not). The
	Guest ledger still gets its credit, so the folio and its ledger agree.
	Not whitelisted: check_in and the kamra_uy patch call it."""
	if not paid_there(res):
		return None
	amount = _platform_line(res)
	if res.get("ota_collect") == PLATFORM and _same_money(res) <= _CENT:
		_keep_same_money(res, 0.0)  # all of it paid what they owe here: this payment is whole, and stays so
	if amount <= _CENT:
		return None
	from kamra.folio import _recalculate, open_folio
	folio = open_folio(res)
	# serialize posts on this folio so a second check-in sees the first
	frappe.db.get_value("Folio", folio, "name", for_update=True)
	from kamra.api import _paid_with_key
	key = platform_payment_key(res.name)
	landed = _paid_with_key(key, reservation=res.name)
	if landed:
		return frappe.db.get_value(
			"Folio Payment", {"parent": landed, "idempotency_key": key}, "name")
	doc = frappe.get_doc("Folio", folio)
	from kamra.localization import assert_payment_mode, default_currency, pack_for
	assert_payment_mode(doc.property, "OTA Prepaid")
	from kamra.business_date import get_business_date
	channel = res.get("channel") or "OTA"
	reference = " ".join(s for s in (res.get("channel"), res.get("ota_ref")) if s)
	doc.append("payments", {
		"posting_date": get_business_date(doc.property),
		"payment_kind": "Payment",
		"mode": "OTA Prepaid",
		"amount": amount,
		"reference": reference[:140] or None,
		# the Property's currency, never the INR schema default (#341)
		"currency": (frappe.get_cached_value("Property", doc.property, "currency")
		             or default_currency(pack_for(doc.property))),
		"idempotency_key": key,
	})
	_recalculate(doc)
	doc.save(ignore_permissions=True)
	row = doc.payments[-1]
	try:
		from kamra.ledger import record_payment_ledger
		record_payment_ledger(doc, row.as_dict())
	except LOST:
		raise  # the transaction is gone, the payment row with it
	except Exception:
		from kamra.privacy import guest_traceback
		frappe.log_error(title="ledger platform payment write failed",
		                 message=guest_traceback(doc))
	from kamra.localization import money_text
	from kamra.savings import log_action
	log_action("payment_received", "Folio", doc.name, doc.property,
	           rationale=f"{money_text(doc.property, amount)} paid by {channel} (OTA)",
	           agent_name="Channel", channel="API")
	return row.name



def _is_platform_key(key: str | None, reservation: str) -> bool:
	"""One of this booking's platform lines: the check-in's key, or a
	modification's (key + ":" + revision). Never a bare startswith: the key
	of RES-2026-00004 is a prefix of RES-2026-000041's."""
	base = platform_payment_key(reservation)
	return bool(key) and (key == base or key.startswith(base + ":"))


def platform_payment_lines(reservation: str) -> list[dict]:
	"""The OTA Prepaid lines the platform's money put on this booking's
	folios (check-in and modifications), oldest first: name, parent,
	amount, idempotency_key, folio_status."""
	rows = frappe.db.sql(
		"""SELECT fp.name, fp.parent, fp.amount, fp.idempotency_key,
		          f.status AS folio_status
		   FROM `tabFolio Payment` fp
		   JOIN `tabFolio` f ON f.name = fp.parent
		   WHERE fp.parenttype = 'Folio' AND f.reservation = %(res)s
		     AND fp.idempotency_key LIKE %(like)s
		   ORDER BY f.creation, fp.idx""",
		{"res": reservation, "like": platform_payment_key(reservation) + "%"}, as_dict=True)
	return [r for r in rows if _is_platform_key(r.idempotency_key, reservation)]


def _lock_folios(folios) -> None:
	"""Serialize with check-in, a modification and the undo on these folios."""
	for name in sorted(set(folios)):
		frappe.db.get_value("Folio", name, "name", for_update=True)


def _offset_guest_credit(doc, row_name: str, amount: float, description: str) -> None:
	"""Offset (part of) a platform line's credit on the Guest ledger with a
	debit that reverses it - the pattern of ledger.reverse_ledger_for_charge.
	Never more than is still credited for the row: a credit that never
	reached the ledger leaves nothing to offset. No try/except: if the
	ledger fails, the caller fails with it (money - better not to change
	the bill than to leave it apart from its ledger)."""
	from kamra.ledger import write_ledger_entry
	entries = frappe.get_all(
		"Folio Ledger Entry",
		filters={"folio": doc.name, "ledger": "Guest", "source_doctype": "Folio Payment",
		         "source_name": row_name},
		fields=["name", "credit", "debit", "transaction_code", "reversal_of"],
		order_by="creation asc")
	net = round(sum(flt(e.credit) - flt(e.debit) for e in entries), 2)
	debit = round(min(flt(amount), net), 2)
	if debit <= _CENT:
		return
	orig = next((e for e in entries if not e.reversal_of), None)
	write_ledger_entry(
		property=doc.property, folio=doc.name, ledger="Guest", debit=debit,
		description=description[:140],
		transaction_code=orig.transaction_code if orig else None,
		reversal_of=orig.name if orig else None,
		source_doctype="Folio Payment", source_name=row_name)


def reverse_platform_payment(res, reason: str) -> float:
	"""Undoing the check-in takes off every OTA Prepaid line the platform's
	money put on the booking's open folios (the check-in's and any
	modification's) and offsets what is still credited for each on the
	Guest ledger; the next check-in posts the line again by its key, so the
	bill keeps one line. Returns the amount taken off (0.0 when none).

	Not whitelisted: only reverse_check_in calls it, after its blocker
	(which lets these lines through only on an Open folio). No try/except
	around the ledger: if it fails the whole reversal fails."""
	_lock_folios(r.parent for r in platform_payment_lines(res.name))
	# read under the lock: a modification may have changed them meanwhile
	lines = [r for r in platform_payment_lines(res.name) if r.folio_status == "Open"]
	if not lines:
		return 0.0
	from kamra.folio import _recalculate
	total = 0.0
	removed: list[tuple] = []
	for folio in dict.fromkeys(r.parent for r in lines):
		doc = frappe.get_doc("Folio", folio)
		if doc.status != "Open":
			continue
		keep = {r.name for r in lines if r.parent == folio}
		rows = [p for p in doc.payments if p.name in keep]
		for p in rows:
			doc.remove(p)
		_recalculate(doc)
		doc.save(ignore_permissions=True)
		for p in rows:
			removed.append((doc, p))
			total += flt(p.amount)
	for doc, p in removed:
		_offset_guest_credit(doc, p.name, flt(p.amount), f"VOID: {p.mode} - check-in reversed")
	total = round(total, 2)
	if removed:
		doc = removed[0][0]
		channel = res.get("channel") or "OTA"
		from kamra.localization import money_text
		from kamra.savings import log_action
		log_action("payment_reversed", "Folio", doc.name, doc.property,
		           rationale=f"{money_text(doc.property, total)} paid by {channel} (OTA) "
		                     "taken off: check-in reversed",
		           agent_name="Channel", channel="Desk")
	return total


def platform_pays_fee(reservation: str, pays: bool) -> float:
	"""The cancellation or no-show fee of a group's room whose guest paid a platform that collects itself: with `pays`, that
	platform's money pays it, as an OTA Prepaid line on its bill (as the commission on the fee of a card that comes without it,
	adjust_platform_payment), and no guest is asked it anywhere; without, or once the room is to come again, that line comes
	off. Asked by who knows what the platform paid (kamra_uy's Caja Mayor, D-HR-231). The difference posted (+/-)."""
	res = frappe.get_doc("Reservation", reservation)
	fee = _billed(res)[0] if pays and res.ota_collect == PLATFORM and res.status in ENDED else 0.0
	if fee <= _CENT and not any(FEE_PAID in r.idempotency_key for r in platform_payment_lines(res.name)):
		return 0.0
	if fee > _CENT:
		# as corrected since, and never more than its bill charges: what the platform paid of a fee taken off is not the guest's to get back
		fixed, total = frappe.db.sql(
			"""SELECT COALESCE(SUM(IF(EXISTS (SELECT 1 FROM `tabFolio Charge` o WHERE o.parent = fc.parent AND o.name = fc.corrects_row
			          AND o.auto_posted = 1), fc.total, 0)), 0), COALESCE(SUM(fc.total), 0)
			   FROM `tabFolio Charge` fc JOIN `tabFolio` f ON f.name = fc.parent
			   WHERE f.reservation = %s AND f.folio_type = 'Guest'""", res.name)[0]
		fee = max(0.0, min(fee + flt(fixed), flt(total)))
	return adjust_platform_payment(res, None, fee=round(fee, 2))


def platform_fee_follows(reservation: str | None) -> float:
	"""After the desk took off, corrected or allowed the fee a platform paid (platform_pays_fee), its line follows. Nothing for
	any other booking."""
	if not reservation or not any(FEE_PAID in r.idempotency_key for r in platform_payment_lines(reservation)):
		return 0.0
	return platform_pays_fee(reservation, True)


def adjust_platform_payment(res, revision: str | None, fee: float | None = None) -> float:
	"""A channel modification with the guest in house brings the platform's
	payment on the bill up to date: what it sold less any advance (the
	check-in's sum, post_platform_payment) against the OTA Prepaid lines
	already there. A longer stay gets a new line keyed by the revision; a
	shorter one takes the difference off the newest lines (a row removed or
	lowered, its Guest credit offset) - never a Refund row, which would show
	money the hotel never paid back. Returns the difference posted (+/-),
	0.0 when there is none.

	A stay with no platform line on its folios and payments beyond its
	advance is left alone (logged): the desk took that money by hand, and
	the target would pay it twice. An advance alone (one that covered the
	whole stay at check-in) is already out of the target: it adjusts.

	A card that comes without the commission (NET_CARD) has that commission as
	its line, with the guest in house or, once the card is charged, on the fee
	of a stay that ended: what the platform pays of it (_fee_line). When the guest
	paid that commission to the platform (platform_keeps) there is no card to wait
	for, and what they paid the hotel over the rest is theirs to get back.

	With `fee`, only the line that pays that much of the fee of a stay that ended (platform_pays_fee).

	Not whitelisted: the channel's modify and what moves the card's money call
	it (follow_card). No try/except around the ledger: if it fails the
	revision fails, and the channel retries it (it is not acked)."""
	net, keeps = _nets_commission(res), platform_keeps(res)
	ended = res.status in ENDED
	if fee is not None:
		net, keeps = True, False
	elif ended:
		if not net or not (keeps or res.get("ota_collect") == VIRTUAL_CARD):
			return 0.0
	elif res.status != "Checked In" or not (net or res.get("ota_collect") == PLATFORM):
		return 0.0
	lines = platform_payment_lines(res.name)
	if fee is None and ended and not keeps and not lines and _card_kept(res) <= _CENT:
		return 0.0  # the platform paid nothing of it yet
	target = _platform_line(res) if fee is None else fee
	if keeps and not lines and target <= _CENT:
		return 0.0  # no bill is opened for nothing
	from kamra.folio import _recalculate, open_folio
	folio = open_folio(res) if fee is None else open_folio(res, ended=True)
	if net and frappe.db.get_value("Folio", folio, "status") != "Open":
		# settled in part: an issued bill is not touched, the one still open is
		folio = frappe.db.get_value("Folio", {"reservation": res.name, "folio_type": "Guest", "status": "Open"})
		if not folio:
			return 0.0
	_lock_folios([folio, *(r.parent for r in lines)])
	lines = platform_payment_lines(res.name)  # read again under the lock
	if fee is not None:
		lines = [r for r in lines if FEE_PAID in r.idempotency_key]
	elif ended and not keeps:
		target = _fee_line(res, flt(frappe.db.get_value("Folio", folio, "balance")) + sum(
			flt(r.amount) for r in lines if r.parent == folio))
	if fee is None and res.ota_collect == PLATFORM and (not lines or (net and _charged_to_a_card(res))) \
			and _hand_payments(res) > _CENT:
		# no platform line and money on the bill beyond the advance (the kamra_uy
		# patch skips a stay whose folio had a payment the desk took by hand):
		# posting the target would pay it twice, so nothing is adjusted - the
		# desk reviews it. An advance alone is already out of the target.
		frappe.log_error(title="platform payment not adjusted",
		                 message=f"{res.name}: " + ("its virtual card was already charged" if lines
		                                            else "no platform line on its folios"))
		return 0.0
	diff = round(target - sum(flt(r.amount) for r in lines), 2)
	if abs(diff) <= _CENT:
		return 0.0
	channel = res.get("channel") or "OTA"
	why = "cancellation fee" if fee is not None else "stay changed" if revision or res.ota_collect != VIRTUAL_CARD else "virtual card"
	if diff > 0:
		key = f"{platform_payment_key(res.name)}{FEE_PAID if fee is not None else ':'}{revision or frappe.generate_hash(length=10)}"
		from kamra.api import _paid_with_key
		if _paid_with_key(key, reservation=res.name):
			return 0.0  # the same revision again
		doc = frappe.get_doc("Folio", folio)
		_append_platform_line(doc, res, diff, key)
		_recalculate(doc)
		doc.save(ignore_permissions=True)
		from kamra.ledger import record_payment_ledger
		record_payment_ledger(doc, doc.payments[-1].as_dict())
	else:
		left = -diff
		docs: dict = {}
		cuts: list[tuple] = []
		for line in reversed(lines):
			if left <= _CENT:
				break
			if line.folio_status != "Open":
				continue
			if line.parent not in docs:
				docs[line.parent] = frappe.get_doc("Folio", line.parent)
			doc = docs[line.parent]
			row = next((p for p in doc.payments if p.name == line.name), None)
			if not row:
				continue
			amount = round(flt(row.amount), 2)
			cut = round(min(amount, left), 2)
			if amount - cut <= _CENT:
				doc.remove(row)
			else:
				row.amount = round(amount - cut, 2)
			cuts.append((doc, line.name, cut))
			left = round(left - cut, 2)
		for doc in docs.values():
			_recalculate(doc)
			doc.save(ignore_permissions=True)
		for doc, row_name, cut in cuts:
			_offset_guest_credit(doc, row_name, cut, f"VOID: OTA Prepaid - {why} {'by' if why == 'stay changed' else 'of'} {channel}")
		if left > _CENT:
			# what is left sits on a closed folio: an issued bill is not touched
			from kamra.privacy import guest_traceback
			frappe.log_error(title="platform payment adjustment left over",
			                 message=guest_traceback(res))
	from kamra.localization import money_text
	from kamra.savings import log_action
	log_action("payment_received" if diff > 0 else "payment_reversed", "Folio", folio,
	           res.property,
	           rationale=f"{money_text(res.property, abs(diff))} "
	                     f"{'more' if diff > 0 else 'less'} paid by {channel} (OTA): {why}",
	           agent_name="Channel", channel="API")
	return diff


def follow_card(reservation: str) -> float:
	"""After money moved on the virtual card of a booking whose platform keeps
	its commission (NET_CARD), on the fee it pays, or the hotel changed the dates
	of one, that commission on the bill follows (adjust_platform_payment). Nothing
	for any other booking."""
	row = frappe.db.get_value("Reservation", reservation, ["channel", "ota_collect", "ota_sent"], as_dict=True)
	if not row or not (platform_keeps(row) or (row.ota_collect == VIRTUAL_CARD and _nets_commission(row))):
		return 0.0
	return adjust_platform_payment(frappe.get_doc("Reservation", reservation), None)


def _charged_to_a_card(res) -> bool:
	"""Whether a payment on the booking's bills carries the virtual card's mark."""
	folios = frappe.get_all("Folio", filters={"reservation": res.name}, pluck="name")
	return any(is_virtual_card_payment(p) for p in frappe.get_all("Folio Payment", filters={
		"parent": ("in", folios or [""]), "parenttype": "Folio", "amount": (">", 0)}, fields=["idempotency_key"]))


def _hand_payments(res) -> float:
	"""What the booking's folios hold in payments that are neither the
	platform's lines nor its advance: their sum less advance_paid (an
	advance stays on the folio as its Advance row)."""
	folios = frappe.get_all("Folio", filters={"reservation": res.name}, pluck="name")
	if not folios:
		return 0.0
	pays = frappe.get_all("Folio Payment", filters={"parent": ("in", folios), "parenttype": "Folio"},
	                      fields=["amount", "idempotency_key"])
	other = sum(flt(p.amount) for p in pays if not _is_platform_key(p.idempotency_key, res.name))
	return round(other - flt(res.advance_paid), 2)


def _append_platform_line(doc, res, amount: float, key: str) -> None:
	"""An OTA Prepaid line on the folio, written as post_platform_payment
	writes the check-in's."""
	from kamra.business_date import get_business_date
	from kamra.localization import assert_payment_mode, default_currency, pack_for
	assert_payment_mode(doc.property, "OTA Prepaid")
	reference = " ".join(s for s in (res.get("channel"), res.get("ota_ref")) if s)
	doc.append("payments", {
		"posting_date": get_business_date(doc.property),
		"payment_kind": "Payment",
		"mode": "OTA Prepaid",
		"amount": amount,
		"reference": reference[:140] or None,
		"currency": (frappe.get_cached_value("Property", doc.property, "currency")
		             or default_currency(pack_for(doc.property))),
		"idempotency_key": key,
	})


# --- the manager's list on Today -------------------------------------------------

def _row_state(r, money: dict, today: date) -> tuple[str, float] | None:
	"""R9 / R10: the list state of one candidate and its amount, or None. A
	booking the hotel does not collect for a platform is there only to refund."""
	due = _due(r.status, money)
	if _owes_refund(r.status, r.ota_collect, due, money):
		return "refund", round(-due, 2)
	if due <= _CENT or r.ota_collect not in HOTEL_COLLECTS:
		return None
	if r.status == "Checked In":
		return "in_house", due
	if r.status == "Checked Out":  # with its virtual card to charge (left_uncharged)
		return "left", due
	if r.status == "No Show":
		return "no_show", due
	if r.status == "Cancelled":
		return "cancelled", due
	check_in = getdate(r.check_in_date)
	if check_in <= today:
		return "arrival", due
	charge_from = getdate(r.ota_charge_from) if r.ota_charge_from else None
	if charge_from and charge_from > today:
		return "upcoming", due
	return "now", due


def _in_credit_in_groups(property: str) -> set:
	"""The bookings to look at because their group's bill, or one of its rooms',
	has money on it: the list says if any of it is over. Of a group's bill, every room
	still to come or in: what that bill has over is told on the one whose check-out settles
	it (group_money.Position.told_on), not always the main room (68N-9)."""
	from kamra.group_money import LIVE

	rows = frappe.db.sql(
		"""SELECT f.reservation, g.master_reservation, IF(f.folio_type = 'Group', g.name, NULL)
		   FROM `tabFolio` f LEFT JOIN `tabReservation` r ON r.name = f.reservation
		   JOIN `tabGroup Booking` g ON g.name = COALESCE(NULLIF(f.group_booking, ''), r.group_booking)
		   WHERE f.property = %s AND f.folio_type IN ('Guest', 'Group') AND f.status != 'Closed' AND f.balance < %s""",
		(property, -_CENT))
	bills = {row[2] for row in rows if row[2]}
	return {n for row in rows for n in row[:2] if n} | set(frappe.get_all("Reservation", filters={
		"group_booking": ("in", list(bills)), "status": ("in", LIVE)}, pluck="name") if bills else ())


def _over_on_cards(property: str, known: set) -> set:
	"""The bookings, besides the `known`, whose platform's virtual card was charged beyond what it
	pays for (card_paid_over): when their guest owes just that, their bill is at zero and nothing
	else says there is money to give back. Only the ones charged more than the least the card can
	bring, told from these figures (the booking without all its tax, the part of it that its bill
	charges once it ended, and the commission), are worked out: the rest, every one that was charged
	right, would make the list slower with each year."""
	out, maybe = set(), []
	mark = f"{VIRTUAL_CARD_KEY}%"
	for r in frappe.db.sql(
			"""SELECT r.name, r.property, r.status, r.channel, r.ota_sent, r.amount_after_tax, r.tax_amount, r.commission_amount,
			          SUM(IF(p.idempotency_key LIKE %(mark)s OR o.idempotency_key LIKE %(mark)s, p.amount, 0)) AS card,
			          SUM(IF(p.mode = 'OTA Prepaid', p.amount, 0)) AS kept,
			          (SELECT SUM(b.grand_total) FROM `tabFolio` b
			           WHERE b.reservation = r.name AND b.folio_type = 'Guest') AS charged
			   FROM `tabReservation` r
			   JOIN `tabFolio` f ON f.reservation = r.name AND f.folio_type = 'Guest'
			   JOIN `tabFolio Payment` p ON p.parent = f.name AND p.parenttype = 'Folio'
			   LEFT JOIN `tabFolio Payment` o ON o.name = p.refund_of
			   WHERE r.property = %(p)s AND r.ota_collect = %(who)s AND r.status IN %(status)s
			   GROUP BY r.name HAVING card > %(cent)s""",
			{"mark": mark, "p": property, "who": VIRTUAL_CARD, "status": (*OPEN, *ENDED), "cent": _CENT}, as_dict=True):
		if r.name in known:
			continue
		total, sold = flt(r.amount_after_tax), _platform_total_sold(r)
		own = max(0.0, total - flt(r.tax_amount))
		least = own if sold is None else min(own, sold)
		if r.status in ENDED:
			least = min(least, flt(r.charged) * (own / total if total else 0.0))
		fee = least * flt(r.commission_amount) / (sold or own) if _nets_commission(r) and (sold or own) else 0.0
		if flt(r.card) > least - max(fee, flt(r.kept)) + 0.01:
			maybe.append(r.name)
	if (load := frappe.flags.get(ONE_LOAD)) is not None:
		load.add(maybe)  # read at once, not one by one (HR-541)
	for name in maybe:
		res = _reservation(name)
		if card_paid_over(res, _guest_payments(res)) > _CENT:
			out.add(name)
	return out


@frappe.whitelist()
@require_perm("Reservation", "handle_stays")
@reads_only
def to_collect(property: str) -> dict:
	"""R9: the channel bookings the hotel collects that still owe money, until
	the guest leaves, and every booking with money to give back, whoever sold
	it - urgent first (refunds, no-shows, late cancels, guests in house,
	arrivals not paid), then by arrival. Every one (up to 200); the board
	shows the first few. One whose bill could not be worked out now comes with no
	amount ("unknown"), and is in no total; so does one with a card payment the desk is asked
	whose it was ("ask", card_asks), until it is answered. One whose virtual card the desk said did not go through
	is not there to collect, nor takes a place (card_declined): it is to be claimed from the platform, on its page;
	only what its guest, in house, owes of their own is, for the hotel to collect (_their_own).
	And one that left with its virtual card to charge, paid by its guest (left_uncharged), till both are settled."""
	assert_property_access(property)
	from kamra.localization import card_payment_modes, pack_for
	from kamra.folio import NOT_VOIDED
	from kamra.payments import GATEWAY_KEY
	today = _local_today(property)
	# The candidates, filtered and ordered in SQL so as few settled ones as can be told there are worked out (the
	# cap counts the ones that show, after _stay_balances: a settled one never takes an owed one's place, HR-546):
	# a stay before arrival owing on the
	# booking total or paid over it (what _stay_balances counts; one that paid just
	# that and its platform's commission too is over: platform_keeps), one in house, or
	# an ended one whose guest folio is not at zero; of those the hotel does not
	# collect for a platform, only the ones paid over (and not given back as a
	# voucher, api._do_cancel); and one paid by the guest without the virtual card's mark while its card
	# pays, which may be asked whose card it was (card_asks) or still owe the card, whatever else was
	# charged to the card with its mark (one half of it, the other still asked or the guest's own); of
	# one that ended, only a payment by a card (card_payment_modes): what can be asked whose card it was (by a card
	# at the desk, not a payment link's, and not given back whole: card_asks),
	# or one said to be the guest's own card and not given back yet: its card is charged whole (card_first);
	# and the guest's own money (cash, a transfer, a payment link) not given back yet: its card is charged
	# whole too (card_first, L60), beyond what the desk typed on its bills (an extra, a forfeited deposit:
	# the guest's own to pay). Cash of a cancelled or no-show stay is never asked: given back, or kept for
	# what the desk typed, it would keep it here for good, oldest first, filling the cap.
	# _stay_balances then decides.
	rows = frappe.db.sql(
		"""SELECT r.name, r.guest_name, r.channel, r.ota_ref, r.status, r.ota_collect,
		          r.check_in_date, r.nights, r.ota_charge_from, r.ota_free_cancel_until, r.ota_card_declined_on, r.group_booking
		   FROM `tabReservation` r
		   LEFT JOIN (SELECT reservation, SUM(payments_total) AS paid, SUM(balance) AS due,
		                     SUM(grand_total) AS charged
		              FROM `tabFolio` WHERE folio_type = 'Guest' GROUP BY reservation) f
		     ON f.reservation = r.name
		   -- the stays of the card's whose guest payments make it one to look at (the branches below), worked out
		   -- in one pass: what went back of each payment and what the desk typed on each stay's bills are summed
		   -- once each, not again for every payment of every stay (L60-1)
		   LEFT JOIN (SELECT DISTINCT g.reservation
		              FROM `tabFolio Payment` p
		              JOIN `tabFolio` g ON g.name = p.parent
		              JOIN `tabReservation` x ON x.name = g.reservation
		              LEFT JOIN (SELECT refund_of, SUM(amount) AS back FROM `tabFolio Payment`
		                         WHERE amount < 0 AND IFNULL(refund_of, '') != '' GROUP BY refund_of) b
		                ON b.refund_of = p.name
		              LEFT JOIN (SELECT t.reservation, SUM(fc.total) AS typed FROM `tabFolio Charge` fc
		                         JOIN `tabFolio` t ON t.name = fc.parent
		                         WHERE fc.auto_posted = 0 AND t.folio_type = 'Guest' AND fc.charge_type != 'Allowance'
		                           AND """ + NOT_VOIDED + """
		                         GROUP BY t.reservation) k
		                ON k.reservation = x.name
		              WHERE x.property = %(p)s AND x.ota_collect = %(card)s AND x.status IN %(asked)s
		                AND g.folio_type = 'Guest' AND p.amount > %(cent)s
		                AND p.payment_kind != 'Security Deposit'
		                AND IFNULL(p.idempotency_key, '') NOT LIKE %(mark)s
		                AND (x.status IN %(open)s
		                     -- what card_asks asks of it: by a card at the desk (not a payment link's, gateway:) and not
		                     -- given back whole; resolved, it would keep the stay here for good, oldest first (HR-546)
		                     OR (IFNULL(p.guest_card, 0) = 0 AND p.mode IN %(cards)s
		                         AND IFNULL(p.idempotency_key, '') NOT LIKE %(link)s
		                         AND p.amount + COALESCE(b.back, 0) > %(cent)s)
		                     OR (p.guest_card = 1 AND p.amount + COALESCE(b.back, 0) > %(cent)s)
		                     OR ((p.mode NOT IN %(cards)s OR IFNULL(p.idempotency_key, '') LIKE %(link)s)
		                         -- the platform's own line is never the guest's money (_is_platform_key, HR-539c)
		                         AND IFNULL(p.idempotency_key, '') != CONCAT(%(plat)s, x.name)
		                         AND IFNULL(p.idempotency_key, '') NOT LIKE CONCAT(%(plat)s, x.name, ':%%')
		                         AND p.amount + COALESCE(b.back, 0) > %(cent)s + COALESCE(k.typed, 0)))) own
		     ON own.reservation = r.name
		   -- those a platform collects, in house, whose guest paid here: in one pass too
		   LEFT JOIN (SELECT DISTINCT g.reservation
		              FROM `tabReservation` x
		              JOIN `tabFolio` g ON g.reservation = x.name AND g.folio_type = 'Guest'
		              JOIN `tabFolio Payment` p ON p.parent = g.name
		              WHERE x.property = %(p)s AND x.ota_collect = 'OTA' AND x.status = 'Checked In'
		                AND p.amount > %(cent)s AND p.payment_kind != 'Security Deposit'
		                AND IFNULL(p.idempotency_key, '') NOT LIKE CONCAT(%(plat)s, '%%')) here
		     ON here.reservation = r.name
		   WHERE r.property = %(p)s
		     AND ((r.ota_collect IN %(who)s
		           AND ((r.status IN %(open)s
		                 AND (ABS(COALESCE(r.amount_after_tax, 0)
		                          - COALESCE(f.paid, r.advance_paid, 0)) > %(cent)s
		                      -- what its bill charges beyond that total (folio.beyond_total, as _charged_apart reads it)
		                      OR COALESCE(r.over_capacity_charge, 0) > 0 OR COALESCE(r.pets, 0) > 0 OR %(cleaning)s
		                      OR r.quote_snapshot LIKE '%%"component": "cleaning_fee"%%'
		                      OR f.charged > %(cent)s
		                      OR (r.ota_collect = %(hotel)s AND r.ota_sent LIKE '%%"net"%%')))
		             OR r.status = 'Checked In'
		             OR (r.status IN %(ended)s AND f.due IS NOT NULL AND ABS(f.due) > %(cent)s)))
		       OR (IFNULL(r.ota_collect, '') NOT IN %(platforms)s
		           AND r.status IN %(here)s
		           AND COALESCE(f.paid, r.advance_paid, 0) - COALESCE(r.amount_after_tax, 0) > %(cent)s)
		       OR (r.ota_collect = %(card)s AND r.status IN %(asked)s AND own.reservation IS NOT NULL)
		       -- one its platform collects, in house, whose guest paid here: with what they paid in Caja Mayor too, some may go
		       -- back (its page and «Hoy» say it). Not by its bill's balance: with all its nights on it, it is in favour no more
		       OR here.reservation IS NOT NULL
		       -- one that left with its card to charge, till it is charged and what the guest paid went back (94A)
		       OR (r.ota_collect = %(card)s AND r.status = 'Checked Out' AND r.ota_card_left_on IS NOT NULL)
		       OR (r.status IN %(ended)s AND f.due < -%(cent)s
		           AND (r.ota_collect = 'OTA' OR NOT EXISTS (
		                SELECT 1 FROM `tabDiscount Voucher` dv WHERE dv.property = r.property
		                  AND dv.voucher_code LIKE CONCAT('CN-', SUBSTRING_INDEX(r.name, '-', -1), '-%%')))))
		   ORDER BY CASE WHEN r.status IN %(ended)s OR r.check_in_date <= %(today)s
		                 THEN 0 ELSE 1 END,
		            r.check_in_date, r.name""",
		{"p": property, "who": HOTEL_COLLECTS, "platforms": COLLECTORS, "open": OPEN, "ended": ENDED,
		 "cleaning": int(flt(frappe.get_cached_value("Property", property, "cleaning_fee")) > 0),
		 "here": (*OPEN, "Checked In"), "cent": _CENT, "today": today,
		 "hotel": HOTEL, "card": VIRTUAL_CARD, "asked": (*OPEN, *ENDED), "mark": f"{VIRTUAL_CARD_KEY}%",
		 "link": f"{GATEWAY_KEY}%", "plat": platform_payment_key(""),
		 "cards": tuple(card_payment_modes(pack_for(property)))}, as_dict=True)
	# what each stay's helpers read of it (its document, guest payments, bills, room type) is read once
	# for all of them, not again for every stay and every helper (one_load, HR-541)
	load = Load()
	with one_load(load):
		return _to_collect_load(load, property, rows, today)


def _to_collect_load(load: Load, property: str, rows: list, today: date) -> dict:
	"""to_collect out of its candidates `rows`, reading what each one's helpers read of it once (`load`): a part
	of them at a time, till LIST_CAP of them show. A settled one takes no place (HR-546), and costs only its part."""
	# what a group's bill, or a virtual card, has over shows beyond the cap, as it did when the cap cut the candidates
	# in SQL: told of every booking, a candidate or not (HR-546)
	more = _in_credit_in_groups(property)
	more |= {r.name for r in _gone_in_credit("f.property = %(property)s", {"property": property})}
	more |= _over_on_cards(property, more)
	# and what a guest paid here and no longer owes, on a booking the platform collects: not a candidate either
	more |= set(party_back(frappe.get_all("Reservation", filters={
		"property": property, "ota_collect": PLATFORM, "status": ("in", (*OPEN, "Checked In"))}, pluck="name")))
	# nor does one whose virtual card did not go through take a place, but what goes back to its guest is told (back_now)
	more |= {n for n in frappe.get_all("Reservation", filters={"property": property, "ota_collect": VIRTUAL_CARD,
		"status": "Checked In", CARD_DECLINED_ON: ("is", "set")}, pluck="name") if back_now(n)}
	# and the guest's own money outside Kamra's bills that goes back to them once the card was charged: their bill
	# is at zero, nothing else there says it (HR-553b); shown only if it does (`outside_back`, below)
	from kamra.reservation_state import paid_outside_to_give_back
	outside = paid_outside_to_give_back(property) - more
	more |= outside
	candidates = len(rows)
	rows += frappe.get_all("Reservation", filters={
		"name": ("in", [n for n in more if n not in {r.name for r in rows}] or [""])}, fields=[
		"name", "guest_name", "channel", "ota_ref", "status", "ota_collect", "check_in_date", "nights",
		"ota_charge_from", "ota_free_cancel_until", CARD_DECLINED_ON, "group_booking"], order_by="check_in_date, name")
	got = (dict(), dict(), dict(), dict())  # money, folios, kinds, lines: of every booking worked out
	done = shown = 0
	while done < candidates and shown < LIST_CAP:
		part = rows[done:done + LIST_CAP]
		_work_out(load, part, today, *got)
		done += len(part)
		shown += sum(1 for r in part if got[3][r.name])
	_work_out(load, [r for r in rows[done:] if r.name in more], today, *got)
	# one whose bill another request held is read again, once, after all the others: with several screens open at once, a
	# row or two came without their figure («No se pudo leer su cuenta»)
	_work_out(load, [r for r in rows if (got[0].get(r.name) or {}).get("unknown")], today, *got)
	money, folios, kinds, lines = got
	more -= {n for n in outside if not (money.get(n) or {}).keys() & {"outside_back", "outside_left", "outside_asks"}}  # no place beyond the cap
	return _to_collect_rows(_shown([r for r in rows if r.name in lines], lines, done, more),
	                        money, folios, kinds, lines, today)


def _work_out(load: Load, rows: list, today: date, money: dict, folios: dict, kinds: dict, lines: dict) -> None:
	"""The money (_with_held), the newest guest folio, the type of each bill money is over on and the list's
	lines (_lines_of) of these bookings, added to what is worked out already."""
	if not rows:
		return
	from kamra.api import _stay_balances
	names = [r.name for r in rows]
	load.add(names)
	# the bill of a guest in house is worked out by posting its nights and rolling them back: that reads
	# what it posts, not the load (api._checkout_projection)
	mine = _with_held(_stay_balances(names))
	for n, x in _asked_by_the_group(rows, mine).items():
		mine[n] = {**mine[n], "group_asks": x}
	money.update(mine)
	for f in frappe.get_all("Folio", filters={"reservation": ("in", names), "folio_type": "Guest"},
	                        fields=["name", "reservation"], order_by="creation asc"):
		folios[f.reservation] = f.name  # the newest guest folio wins
	# the bills money is over on: a refund from a group's own bill has none of the card's
	kinds.update(dict(frappe.get_all("Folio", filters={"name": ("in", [
		f for m in mine.values() for f, _x in m.get("over") or () if f] or [""])}, fields=["name", "folio_type"],
		as_list=True)))
	lines.update(_lines_of(rows, mine, today))


def _asked_by_the_group(rows, money: dict) -> dict:
	"""{room: what its group's bill still lacks and no room's own figures say}: with several of its rooms in house the page of
	each says «The group owes», and the list said nothing till only one was left. Once a group, on the room that leaves last
	(the main one, of several, as _tell_groups_over)."""
	from kamra.group_money import in_the_end

	owe = {r.name: x for r in rows if r.status == "Checked In" and not (m := money.get(r.name) or {}).get("unknown")
	       and (x := flt(m.get("group_owes"))) > _CENT}
	if not owe:
		return {}
	inside: dict = {}  # its rooms in the list's hands, by group: its position does not read when each leaves
	for r in frappe.get_all("Reservation", filters={
			"group_booking": ("in", list({r.group_booking for r in rows if r.name in owe})), "status": "Checked In",
			"ota_collect": ("in", HOTEL_COLLECTS)}, fields=["name", "group_booking", "check_out_date"]):
		inside.setdefault(r.group_booking, []).append(r)
	out: dict = {}
	for group, stays in inside.items():
		position = in_the_end(group)
		stays = [r for r in stays if r.name in position.covered]
		last = _leave_last(stays) if stays else [None]
		name = position.main_name if position.main_name in last else last[-1]
		if name not in owe:
			continue
		in_caja = position.unpaid() - owe[name]  # what the group's money in Caja Mayor pays of it (_group_left)
		# the fees of the rooms that will not come are asked on their own rows (74A); a company on credit's bill has none
		fees = 0.0 if position.on_credit else sum(f.balance for f in position.unpaid_fees())
		if (x := round(position.with_the_last() - in_caja - fees, 2)) > _CENT:
			out[name] = x
	return out


def _shown(rows, lines: dict, candidates: int, more: set) -> list:
	"""The bookings «Hoy» shows, in its order: the candidates (the first `candidates` of `rows`, by urgency
	and arrival) up to LIST_CAP of them with something to show (`lines`) - one with nothing, settled, takes no
	place - and then every one with money over on a group's bill or a virtual card (`more`) that is not among
	them, by arrival, as when the cap cut the candidates in SQL (HR-546)."""
	head, shown = [], 0
	for r in rows[:candidates]:
		if shown >= LIST_CAP:
			break
		head.append(r)
		shown += bool(lines[r.name])
	taken = {r.name for r in head}
	return head + sorted((r for r in rows if r.name in more and r.name not in taken),
	                     key=lambda r: (str(r.check_in_date or ""), r.name))


def _lines_of(rows, money: dict, today: date) -> dict:
	"""{booking: [(it, state, amount, folio)]}: what the list shows of each of `rows` out of its `money`
	(_with_held); [] for a settled one. A booking may have money over on two folios."""
	of: dict = {}
	for r in rows:
		lines = of.setdefault(r.name, [])
		mine = money.get(r.name) or {}
		# a room that pays its own bill, with what its group's bill has over told on it: the check-out gives that back from
		# the group's bill and collects the room's own on its bill, each on its own line. Only what goes back showed, and
		# nothing of the 44 its check-out collects (L68c-d-1, 68N-10): what goes back as before, and what it owes after
		both = mine.get("pays_own") and mine.get("over") and not mine.get("unknown")
		if both:
			lines += [(r, "refund", x, folio) for folio, x in mine["over"]]
			mine = {k: v for k, v in mine.items() if k != "over"}
		if mine.get("unknown") and not mine.get("over"):
			lines.append((r, "unknown", None, None))  # no figure rather than one that is not
			continue
		if card_asks(r):  # whose a card payment was is asked on its page first: no figure till then (D-HR-169)
			lines.append((r, "ask", None, None))
			continue
		if mine.get("outside_back"):  # the guest's own money outside the bills, to give back: the card was charged
			lines.append((r, "refund", mine["outside_back"]["amount"], OUTSIDE))
		elif mine.get("outside_left"):  # what is left there beyond what the stay owes, its price down since (73C)
			lines.append((r, "refund", mine["outside_left"]["amount"], OUTSIDE))
		if mine.get("back_now"):  # before its card, which did not go through
			lines.append((r, "refund", mine["back_now"], None))
		if (card := card_pending(r.name, r.status, r.ota_collect, mine)) > _CENT:
			mine = {"due": card}  # the card first: what the guest paid over goes back after
		over, owes = over_on_card(r, mine)
		if over:  # what goes back to the card, and what the guest still owes, each on its own
			if not both:  # what goes back is told above
				lines.append((r, "refund", over, None))
			mine = {"due": owes}
		got = _row_state(r, mine, today)
		if not got or (both and got[0] == "refund"):
			continue
		if got[0] != "refund" and not mine.get("over") and r.get(CARD_DECLINED_ON) and card_declined(r) \
				and not (money.get(r.name) or {}).get("card_outside"):
			# its card did not go through: to be claimed from the platform, not to collect - no place (HR-557);
			# charged after all in Caja Mayor («Sí», `card_outside`), what is left is the guest's, as the page says (HR-553i).
			# What its guest owes of their own is collected at check-out, card or no card: told here too (106C)
			whole = money.get(r.name) or {}
			if (own := _their_own(r, over_on_card(r, whole)[1], whole)) > _CENT:
				lines.append((r, "in_house", own, THEIR_OWN))
			continue
		lines += [(r, "refund", x, folio) for folio, x in mine["over"]] if mine.get("over") else [(r, *got, None)]
	for r in rows:  # apart from its own, whatever that is
		if x := (money.get(r.name) or {}).get("group_asks"):
			of[r.name].append((r, "in_house", x, THE_GROUPS))
	return of


def _to_collect_rows(rows, money: dict, folios: dict, kinds: dict, of: dict, today: date) -> dict:
	"""to_collect's list of these bookings (_shown), in their order, out of their `money` (_with_held), their
	newest guest folio (`folios`), the type of each bill money is over on (`kinds`) and their lines (`of`)."""
	out, owed, refunds = [], [0, 0.0], [0, 0.0]
	lines = [x for r in rows for x in of[r.name]]
	for r, state, amount, folio in lines:
		group = folio == THE_GROUPS
		collector = HOTEL if group or folio == THEIR_OWN else r.ota_collect or HOTEL
		mine = (money.get(r.name) or {}) if folio == OUTSIDE else {}
		outside, left = mine.get("outside_back"), mine.get("outside_left")
		folio = None if folio in (OUTSIDE, THE_GROUPS, THEIR_OWN) else folio
		if collector == VIRTUAL_CARD and state not in ("refund", "unknown", "ask"):
			# its card charged in Caja Mayor (`card_outside`): paid, as the page says; what is left is the guest's (HR-553g)
			card = 0.0 if (money.get(r.name) or {}).get("card_outside") else card_due(r.name)
			if card > _CENT:
				amount = min(card, amount) if r.status in ENDED else card
			else:  # the card was charged: what is left is the guest's own
				collector = HOTEL
		if amount is not None:
			tally = refunds if state == "refund" else owed
			tally[0] += 1
			tally[1] = round(tally[1] + amount, 2)
		ref = (r.ota_ref or "").strip()
		out.append({
			"name": r.name, "guest_name": r.guest_name, "channel": r.channel,
			"ota_ref_tail": f"…{ref[-3:]}" if ref else None,
			"status": r.status, "collector": collector,
			"check_in_date": _iso(r.check_in_date), "nights": int(r.nights or 0),
			"charge_from": _iso(r.ota_charge_from),
			"free_cancel_until": _iso(r.ota_free_cancel_until),
			"amount": amount, "folio": None if left or group else folio or folios.get(r.name), "state": state,
			"group": group,  # what the bill of its group lacks, not its own
			"parts": None if state != "refund" or r.ota_collect != VIRTUAL_CARD or outside or left
				else _gone_parts(r, money.get(r.name) or {}) or refund_parts(r, amount) if (not folio or kinds.get(folio) == "Guest")
				else {"card": 0.0, "guest": amount},  # a group's own bill has none of the card's
			# what goes back of the guest's own money outside Kamra's bills, in its currency, and where (HR-553b)
			# and what is left there of a stay that costs less now (`left`), as its page says it
			"outside": {"text": outside["text"], "by": outside["by"]} if outside
			else {"text": None, "by": left["by"], "left": True, **({"card": True} if left.get("card") else {})} if left else None,
		})
	return {"count": owed[0], "total": owed[1],
	        "refunds": {"count": refunds[0], "total": refunds[1]},
	        "today": str(today), "rows": out}
