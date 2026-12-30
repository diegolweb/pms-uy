"""How many people a confirmed booking is for, changed by the desk before check-in ("Change guests").

The total follows the party by the same code as every other change of a stay (api._reprice_preview, the one the save
runs), and the desk sees it before it saves: change_party wants that figure back. The desk may also keep the total as it
is, and charge the party's price later. A platform's booking always keeps it, whoever priced it here: what the platform
sold is not the hotel's to change by adding a guest. What is already paid is never touched; what is left to pay follows
the total.

What the guests of a platform's booking cost beyond what it sold may be charged at the hotel, if the desk says so and for
as much as it says (_difference): as a charge on the guest's folio when the platform takes the money of the booking, one a
booking (folio.party_difference); in the booking's total when the hotel does."""

from __future__ import annotations

import frappe
from frappe import _
from frappe.utils import cint, date_diff, flt, getdate

from kamra.authz import require_perm
from kamra.lost_race import retry_lost_race, stay_property
from kamra.over_paid import bell_if_over

CENT = 0.005


def _collected_there(doc) -> bool:
	"""The platform takes the guest's money, itself or with its virtual card: the hotel cannot change the price here
	(api._stay_total_blocker)."""
	from kamra.channel_manager import canonical_channel
	from kamra.channel_payments import PLATFORM, PLATFORM_ALWAYS, VIRTUAL_CARD
	collect = doc.get("ota_collect")
	return collect in (PLATFORM, VIRTUAL_CARD) or (
		not collect and canonical_channel(doc.get("channel")) in PLATFORM_ALWAYS)


def _why_kept(doc) -> str | None:
	"""Why the total, or part of it, does not follow the party: `collected` (the platform charges it), `platform` (it set
	the price), `whole` (typed as a whole at the desk) or `nights` (some nights have a typed price). None when it does."""
	if doc.source == "OTA":
		return "collected" if _collected_there(doc) else "platform"
	if any(flt(r.get("hand_price")) > 0 for r in doc.stay_night_rows()):
		return "nights"
	return None if cint(doc.get("auto_price")) else "whole"


def _require_room_for_them(doc) -> None:
	"""The rule the save applies (Reservation.validate_occupancy), said with the way out: another room first."""
	try:
		doc.validate_occupancy()
	except frappe.ValidationError:
		kind = frappe.db.get_value("Room Type", doc.room_type, ["room_type_name", "max_total_occupants"], as_dict=True)
		sleeps = cint(kind.max_total_occupants)
		people = cint(doc.adults) + max(0, cint(doc.children) - cint(doc.get("infants"))) + cint(doc.get("over_capacity_guests"))
		if cint(doc.adults) < 1 or not sleeps or people <= sleeps:
			raise  # not a matter of how many they are: its own words
		frappe.clear_last_message()
		name = kind.room_type_name or doc.room_type
		if doc.room:
			text = _("Room {0} ({1}) sleeps {2}. To add guests, change the room first.").format(
				frappe.db.get_value("Room", doc.room, "room_number") or doc.room, name, sleeps)
		else:
			text = _("A {0} room sleeps {1}. To add guests, change the room first.").format(name, sleeps)
		frappe.throw(text, title=_("Room capacity"))


def _keep_the_price(doc, out: dict) -> dict:
	"""No night moves: the lock is keyed again, as a move to another room that keeps the price does (api.move_reservation).
	Nights added later take the rate of the party the booking is for then."""
	if out["reprices"]:
		doc.rate_lock_key = doc.rate_lock_key_for(doc.quote_inputs())
		doc.price_kept_for = doc.sold_as_key()
		out.update(new_amount=out["current_amount"], difference=0.0, needs_confirmation=False, reprices=False, nights=[])
	return out


def _put_party(doc, adults, children, keep_price=0) -> dict:
	"""Put the new party on the booking, in memory, and what its bill becomes (api._reprice_preview's answer). The preview
	and the save both run it. The party it already has changes nothing, but on a booking whose price was kept: that one
	may still take the price of its party."""
	from kamra.api import _reprice_preview, _unchanged_price
	if doc.status != "Confirmed":
		frappe.throw(_("Guests can only be changed on a confirmed booking, before check-in."))
	adults = cint(adults)
	children = cint(doc.children) if children in (None, "") else max(0, cint(children))
	if (adults, children) == (cint(doc.adults), cint(doc.children)):
		if cint(keep_price) or doc.source == "OTA" or not doc.get("price_kept_for") \
				or doc.price_kept_for != doc.sold_as_key():
			return _unchanged_price(doc)
		doc.rate_lock_key = doc.price_kept_for = None
		return _reprice_preview(doc)
	changes = {"adults": adults, "children": children}
	if cint(doc.get("infants")) > children:
		changes["infants"] = children
	doc.update(changes)
	_require_room_for_them(doc)
	out = _reprice_preview(doc, **changes)
	return _keep_the_price(doc, out) if cint(keep_price) or doc.source == "OTA" else out


def _difference_goes(doc) -> str | None:
	"""Where the difference of a platform's party is charged: `charge`, on the guest's folio, when the platform takes the
	booking's money (or a charge is there from when it did); `total`, in the booking's total, when the hotel does. None
	when it is not charged here: a booking no platform sold (its total follows the party), and one whose total cannot be
	set by hand or is for other dates than the platform's."""
	from kamra.api import _stay_total_blocker
	from kamra.channel_manager import sent_by_platform
	from kamra.folio import party_difference
	if doc.source != "OTA":
		return None
	if _collected_there(doc) or party_difference(doc.name):
		return "charge"
	sent = sent_by_platform(doc)
	if any(sent.get(k) and getdate(sent[k]) != getdate(doc.get(f)) for k, f in (
			("check_in", "check_in_date"), ("check_out", "check_out_date"))):
		return None
	return None if _stay_total_blocker(doc) else "total"


def _hotel_price(doc, **sold) -> tuple[float, float] | None:
	"""What the hotel asks today for the nights of a booking, the room and its meals, with the quoted tax and before it: for
	its party, or for what the platform sold (`sold`). None when some night has no price."""
	from kamra.pricing import NightWithoutPrice, quote
	kept = {f: doc.get(f) for f in sold}
	doc.update(sold)
	try:
		inputs = doc.quote_inputs()
	finally:
		doc.update(kept)
	for own in ("night_prices", "agreed_rate", "voucher_code", "voucher_amount", "over_capacity_charge", "pets"):
		inputs.pop(own, None)  # the hotel's price, not what was agreed on this booking
	try:
		# as Reservation.requote prices what a platform sold
		q = quote(**inputs, check_restrictions=False, smaller_room_rule=False, exclude_reservation=doc.name)
	except NightWithoutPrice:
		frappe.clear_last_message()
		return None
	lines = [ln for ln in q["line_items"] if ln["component"] in ("accommodation", "meal_plan")]
	before = sum(flt(ln["amount"]) for ln in lines)
	return round(before + sum(flt(ln["tax_amount"]) for ln in lines), 2), before


def _sold_party(doc) -> dict | None:
	"""The room type and the guests the platform sold; None when it is not kept (an old booking)."""
	from kamra.channel_manager import sent_by_platform
	sent = sent_by_platform(doc)
	if not doc.get("ota_room_type") or not cint(sent.get("adults")):
		return None
	children = cint(sent.get("children"))
	return {"room_type": doc.ota_room_type, "adults": cint(sent["adults"]), "children": children,
	        "infants": min(cint(doc.get("infants")), children)}


def _charge_text(doc) -> str:
	"""What the charge says on the folio, in the hotel's language as the rest of its lines."""
	from kamra.notifications import in_desk_language
	nights = max(1, date_diff(doc.check_out_date, doc.check_in_date))
	sold = _sold_party(doc)
	more = cint(doc.adults) + cint(doc.children) - (sold["adults"] + sold["children"] if sold else 0)

	def say():
		if sold and more > 1:
			return (_("Extra guests, {0} night") if nights == 1 else _("Extra guests, {0} nights")).format(nights)
		return (_("Extra guest, {0} night") if nights == 1 else _("Extra guest, {0} nights")).format(nights)
	return in_desk_language(doc.property, say)


def _difference_tax(doc, goes: str) -> float:
	"""The tax % on the difference, the room's: of the charge, that of the first night (its stay_date); in the total, what
	its nights carry between them."""
	from kamra.folio import _booked_tax, _room_gst
	if goes == "charge":
		return _booked_tax(doc, "Misc", _charge_text(doc), _room_gst(doc), doc.check_in_date)
	rows = doc.stay_night_rows()
	net = sum(flt(r.rate) for r in rows)
	return sum(flt(r.rate) * flt(r.gst_rate) for r in rows) / net if net else 0.0


def _with_tax(amount: float, pct: float) -> float:
	return flt(flt(amount) * (1 + pct / 100), 2)


def _difference(doc, goes: str) -> dict:
	"""What the party of a platform's booking (`doc`, with the party it is to have) costs beyond what the platform sold,
	before tax: `suggested`, the less of
	- what its guests add: the hotel's price for them in this room less its price for what was sold, both of today;
	- what is missing to today's price: that same price less what the booking is worth.
	The first alone would charge twice a room already paid whole; the second alone, the promotion they bought. Never below
	0, and 0 for no more guests than were sold; None when a night has no price.

	`amount`: what is charged now for it, the live charge or what the total is over what was sold. `short`: the second
	figure, whatever the first."""
	from kamra.channel_payments import _own_total
	from kamra.folio import party_difference
	live = party_difference(doc.name) if goes == "charge" else None
	now, sold = _hotel_price(doc), _sold_party(doc)
	net = now[1] / now[0] if now and now[0] else 1.0
	worth, over = _own_total(doc), 0.0
	if goes == "total" and flt(doc.get("ota_replaced_total")):
		over = max(0.0, round(worth - flt(doc.ota_replaced_total), 2))
	worth = round(worth - over, 2)
	suggested = short = None
	if now:
		suggested = short = round(now[0] - worth, 2)
		if sold:
			was = _hotel_price(doc, **sold)
			suggested = min(short, round(now[0] - was[0], 2)) if was else None
			if cint(doc.adults) <= sold["adults"] and \
					cint(doc.adults) + cint(doc.children) <= sold["adults"] + sold["children"]:
				suggested = 0.0
		if suggested is not None:
			suggested = max(0.0, suggested)
	return frappe._dict(
		live=live, amount=live.amount if live else flt(over * net, 2), short=short,
		suggested=None if suggested is None else flt(suggested * net, 2), tax=_difference_tax(doc, goes),
		now=now[0] if now else None, sold=sold, sold_price=round(now[0] - suggested, 2) if now and suggested else None)


def _may_charge_it() -> bool:
	return bool(frappe.has_permission("Folio", "bill", ignore_share_permissions=True))


def _difference_shown(doc, kept_balance: float | None) -> dict | None:
	"""party_preview's `extra`."""
	from kamra.channel_payments import VIRTUAL_CARD, _nets_commission, _platform_took, guest_part
	goes = _difference_goes(doc) if _may_charge_it() else None
	if not goes:
		return None
	x = _difference(doc, goes)
	charged = x.live.total if x.live else _with_tax(x.amount, x.tax)
	left = kept_balance
	if left is not None:
		if doc.get("ota_collect") == VIRTUAL_CARD and left > 0:
			left = guest_part(doc, left)  # the rest is the card's
		left = round(left - charged, 2)
	return {
		"how": goes, "suggested": x.suggested, "amount": x.amount, "charged": charged,
		"with_tax": _with_tax(x.amount or x.suggested or 0, x.tax), "tax_rate": x.tax,
		"now_price": x.now, "sold_price": x.sold_price,
		"sold_type": frappe.db.get_value("Room Type", x.sold["room_type"], "room_type_name") if x.sold else None,
		"sold_guests": x.sold["adults"] + x.sold["children"] if x.sold else None,
		"balance": left, "platform_amount": round(_platform_took(doc), 2),
		# one that brings the price less a commission does not pay that amount
		"card": doc.get("ota_collect") == VIRTUAL_CARD and not _nets_commission(doc), "stuck": _stuck(x.live),
	}


def _stuck(live) -> str | None:
	"""Why the charge is not changed here (folio.party_difference); None when it can be."""
	if not live or not live.stuck:
		return None
	return _("The charge for the extra guest is on a closed folio: it cannot be changed here.") if live.stuck == "closed" \
		else _("The charge for the extra guest is split in several lines: change it on the folio.")


def _agreed_amount(value) -> float:
	"""What the desk typed, to the cent; refused when it is not an amount, or below zero."""
	from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
	try:
		amount = Decimal(str(value).strip())
		amount = amount.quantize(Decimal("0.01"), ROUND_HALF_UP) if amount.is_finite() else Decimal(-1)
	except InvalidOperation:
		amount = Decimal(-1)
	if amount < 0:
		frappe.throw(_("Enter the difference to charge: zero or more."))
	return float(amount)


def _checked_difference(doc, extra_amount, expected_extra) -> tuple[str, dict, float] | None:
	"""(where it goes, what it is now, what it is to be) of the difference the desk asks for; None when it is that already.
	Refused by who may not bill, on a booking without one, and against a figure that is no longer the one it saw."""
	from kamra.api import PriceConfirmationRequired
	from kamra.localization import money_text
	if not _may_charge_it():
		frappe.throw(_("Only who may post charges on a folio can charge the difference."), frappe.PermissionError)
	amount, goes = _agreed_amount(extra_amount), _difference_goes(doc)
	if not goes:
		frappe.throw(_("The difference cannot be charged from here on this booking."))
	x = _difference(doc, goes)
	if abs(flt(expected_extra) - x.amount) >= 0.01:
		frappe.throw(_("The difference charged is {0} now, not the {1} you were shown. Look at it again and save.").format(
			money_text(doc.property, x.amount), money_text(doc.property, flt(expected_extra))),
			exc=PriceConfirmationRequired, title=_("Confirm the new price"))
	if abs(amount - x.amount) < CENT:
		return None
	if why := _stuck(x.live):
		frappe.throw(why)
	return goes, x, amount


def _charge_difference(doc, live, amount: float) -> None:
	"""One charge a booking: the one it has goes, and the new one, if any, is put on the same folio."""
	from kamra.api import _open_before_check_in, _post_folio_charge
	from kamra.folio import PARTY_DIFFERENCE
	folio = live.folio if live else _open_before_check_in(doc)
	if live:
		_take_off(doc, live)
	if amount > 0:
		_post_folio_charge(folio, "Misc", _charge_text(doc), amount, gst_rate=_difference_tax(doc, "charge"),
		                   reservation=doc.name, stay_date=str(getdate(doc.check_in_date)),
		                   idempotency_key=PARTY_DIFFERENCE + doc.name)
	_settle(doc, folio)


def _take_off(doc, live) -> None:
	from kamra.folio import void_charge
	from kamra.notifications import in_desk_language
	void_charge(live.folio, live.row, in_desk_language(doc.property, lambda: _("The guests changed")))


def _settle(doc, folio: str) -> None:
	"""What follows a line put on or taken off a bill (api.void_folio_charge)."""
	from kamra.channel_payments import follow_card
	from kamra.group_money import settle_folio
	settle_folio(folio)
	follow_card(doc.name)


@frappe.whitelist()
@require_perm("Reservation", "plan_stays")
@retry_lost_race
def party_preview(reservation: str, adults: int, children: int | None = None) -> dict:
	"""What another number of guests would do to a confirmed booking, before anything changes: the total now and after
	(`current_amount`, `new_amount`), what is paid and what is left to pay after it (`new_balance`, below zero when the
	guest is in credit; `kept_balance`, when the total is kept as it is), and why the total does not follow the party, when
	it does not (`kept`, see _why_kept, and `channel`). Refused when the room does not sleep them. Nothing is written.
	change_party wants the total the desk chose back as expected_total: `new_amount`, or `current_amount` with
	keep_price=1. Who may: api._can_price_booking. Not an agent tool.

	`extra`, on a platform's booking whose guests may be charged the difference here by who asks (None otherwise): `how`
	(`charge` on the folio, `total` in the booking's total), `suggested` (None when a night has no price) and `amount`,
	what is charged now, before tax (_difference); `with_tax`, one or the other with it at `tax_rate`; `charged`, `amount`
	with it; `now_price` for these guests, `sold_price` for what was sold (`sold_type`, `sold_guests`); `balance`, what is
	left for the guest to pay without any of it; `platform_amount`, what the platform collects, and `card`, whether its
	virtual card pays just that; `stuck`, why it cannot be
	changed here. change_party takes it as extra_amount and expected_extra (`amount`)."""
	from kamra.api import _invoiced_beyond, _require_booking_price_right, _stay_balance_after, _unchanged_price
	from kamra.crs import assert_property_access
	_require_booking_price_right()
	doc = frappe.get_doc("Reservation", reservation)
	assert_property_access(doc.property)
	was = (cint(doc.adults), cint(doc.children))
	_paid, kept_balance = _stay_balance_after(doc, _unchanged_price(doc))
	out = _put_party(doc, adults, children)
	now = (cint(doc.adults), cint(doc.children))
	paid, balance = _stay_balance_after(doc, out)
	return {
		"current": {"adults": was[0], "children": was[1]}, "adults": now[0], "children": now[1],
		"changes": now != was,
		"current_amount": out["current_amount"], "new_amount": out["new_amount"], "difference": out["difference"],
		"paid": paid, "new_balance": balance, "kept_balance": kept_balance, "invoiced": _invoiced_beyond(doc, out["new_amount"]),
		"kept": _why_kept(doc), "channel": (doc.get("channel") or "OTA") if doc.source == "OTA" else None,
		"extra": _difference_shown(doc, kept_balance),
	}


@frappe.whitelist(methods=["POST"])
@require_perm("Reservation", "plan_stays")
@retry_lost_race(turn=stay_property)
@bell_if_over("reservation", "Reservation")
def change_party(reservation: str, adults: int, children: int | None = None, expected_total=None,
                 keep_price: int = 0, extra_amount=None, expected_extra=None) -> dict:
	"""Change how many guests a confirmed booking is for. Call party_preview first, show its new total and pass it as
	`expected_total`: the save is refused when the booking's new total is another by then. keep_price=1 changes the guests
	alone: no night moves, and expected_total is the total it has. Without it, the nights, their tax, what the
	booking page asks for and the bill follow the total, and a payment link for another amount is annulled. The guest is
	told nothing. Who may: api._can_price_booking. Not an agent tool.

	`extra_amount`, on a platform's booking with party_preview's `extra`: what the guests pay here beyond what was sold,
	before tax. None leaves it as it is, 0 takes it off, more than that is all there is of it. expected_total is then the
	total the booking has, and `expected_extra` the `amount` that was shown; with another by then, it is refused. `credit`
	in the answer: what the guest is owed back once it went down."""
	from kamra.api import _advance_with_total, _check_stay_total, _put_stay_total, _require_booking_price_right, _require_shown_total
	from kamra.crs import assert_property_access
	from kamra.kamra.doctype.reservation.reservation import lock_property_for_inventory
	from kamra.localization import money_text
	from kamra.payments import annul_outdated_links
	_require_booking_price_right()
	property = frappe.db.get_value("Reservation", reservation, "property")
	assert_property_access(property)
	# the property before the booking, as a platform's change takes them
	lock_property_for_inventory(property)
	doc = frappe.get_doc("Reservation", reservation, for_update=True)
	was, was_total, was_tax = (cint(doc.adults), cint(doc.children)), flt(doc.amount_after_tax), flt(doc.tax_amount)
	out = _put_party(doc, adults, children, keep_price)
	_require_shown_total(property, out, expected_total)
	now = (cint(doc.adults), cint(doc.children))
	extra = None if extra_amount in (None, "") else _checked_difference(doc, extra_amount, expected_extra)
	if now == was and not out["reprices"] and not extra:
		return {"ok": True, "adults": now[0], "children": now[1], "previous_amount": was_total,
		        "amount_after_tax": was_total, "link_notice": None, "credit": 0.0}
	if extra and extra[0] == "total":
		goes, x, amount = extra
		out["new_amount"] = round(was_total - _with_tax(x.amount, x.tax) + _with_tax(amount, x.tax), 2)
		_put_stay_total(doc, _check_stay_total(doc, out["new_amount"]))
	if out["needs_confirmation"]:
		advance = _advance_with_total(frappe._dict(doc.as_dict(), amount_after_tax=out["new_amount"]), was_total, was_tax)
		if advance is not None:
			doc.advance_due = advance
	if now != was or out["reprices"] or (extra and extra[0] == "total"):
		doc.save(ignore_permissions=True)  # the role was checked above; a Revenue Manager has no write
	if abs(flt(doc.amount_after_tax) - out["new_amount"]) >= 0.005:
		frappe.throw(_("The new total could not be saved as {0}. Nothing was changed.").format(
			money_text(property, out["new_amount"])))
	charged = None
	if extra and extra[0] == "charge":
		_charge_difference(doc, extra[1].live, extra[2])
		charged = (extra[1].amount, extra[2])
	_record(doc, was, was_total, charged)
	# last, because the gateway cannot be rolled back
	links = annul_outdated_links(doc, was_total, refuse=True, charges_changed=bool(charged))
	return {"ok": True, "adults": now[0], "children": now[1], "previous_amount": was_total,
	        "amount_after_tax": flt(doc.amount_after_tax), "link_notice": links["notice"],
	        "credit": _credit(doc) if extra and extra[2] < extra[1].amount else 0.0}


def _paid_apart_over(doc) -> float:
	"""Of a booking the platform collects, what the guest's own money outside Kamra's bills has over what is left for them
	to pay here (channel_payments.paid_outside_now; of one its virtual card pays, guests_outside_left)."""
	from kamra.channel_payments import VIRTUAL_CARD, guests_outside_left, left_to_take_here, paid_outside_now
	if doc.get("ota_collect") == VIRTUAL_CARD:
		return max(0.0, round(guests_outside_left(doc, ask=True) - left_to_take_here(doc), 2))
	return flt(((paid_outside_now(doc) or {}).get("over") or {}).get("amount"))


def _credit(doc) -> float:
	"""What the guest has paid here over what the stay costs them now, on its bills or outside them: before check-in the
	booking's page stops at 0."""
	from kamra.api import _stay_balance_after, _unchanged_price
	from kamra.channel_payments import over_paid_here
	if _collected_there(doc):
		return round(over_paid_here(doc) + _paid_apart_over(doc), 2)
	return max(0.0, -flt(_stay_balance_after(doc, _unchanged_price(doc))[1]))


def platform_changed(doc, was_worth: float) -> float:
	"""The platform changed the dates, the room, the guests or the price of a booking (`doc`, saved) with a charge at the
	hotel for more guests than it sold: when the platform charges them now, that charge goes and the desk is told; else it
	stays, and the desk is told when it would be another. `was_worth`: what the booking was worth before
	(channel_payments._own_total). What the charge was, with its tax, when it went; else 0."""
	from kamra.channel_manager import _tell_desk
	from kamra.channel_payments import _own_total
	from kamra.localization import money_text
	x = _difference(doc, "charge")
	if not x.live:
		return 0.0
	# they are among those it sold now, and its price has them in: it is today's, or it went up by that much
	theirs = x.suggested == 0 and (flt(x.short) < 0.01 or _own_total(doc) - was_worth >= x.amount - 0.01)
	if theirs and not x.live.stuck:
		_take_off(doc, x.live)
		_settle(doc, x.live.folio)
		_tell_desk(doc, lambda: _("{0} now collects the extra guest: the {1} charge was removed.").format(
			doc.get("channel") or _("The OTA"), money_text(doc.property, x.live.total)), to_author=True)
		return x.live.total
	if x.suggested is None or abs(x.suggested - x.amount) >= 0.01:
		tell_to_check(doc)
	return 0.0


def tell_to_give_back(doc, taken_off: float) -> None:
	"""The desk is told what of a charge that went by itself (platform_changed) the guest had already paid. Called once the
	platform's payment follows the new total. On its bill and still to come, over_paid.bell_if_over says it."""
	from kamra.channel_manager import _tell_desk
	from kamra.localization import money_text
	back = min(taken_off, _credit(doc) if doc.status == "Checked In" else _paid_apart_over(doc))
	if back > 0.01:
		_tell_desk(doc, lambda: _("The guest had already paid for the extra guest: give {0} back.").format(
			money_text(doc.property, back)), to_author=True)


def tell_to_check(doc) -> None:
	"""The stay changed and its charge for more guests than were sold did not: the desk looks at it."""
	from kamra.channel_manager import _tell_desk
	from kamra.folio import party_difference
	from kamra.localization import money_text
	live = party_difference(doc.name)
	if live:
		_tell_desk(doc, lambda: _("The booking changed and has a {0} charge for an extra guest: check it.").format(
			money_text(doc.property, live.total)), to_author=True)


def _record(doc, was: tuple[int, int], was_total: float, charged: tuple[float, float] | None = None) -> None:
	"""The trail of the change: a comment on the booking and the action log, with the total's change or that it was kept,
	and what is charged at the hotel for the difference (`charged`: before and now)."""
	from kamra.localization import money_text
	from kamra.panel_language import kept_language
	from kamra.savings import log_action
	before, after = money_text(doc.property, was_total), money_text(doc.property, doc.amount_after_tax)
	now, same = (cint(doc.adults), cint(doc.children)), abs(flt(doc.amount_after_tax) - was_total) < 0.005
	with kept_language():
		doc.add_comment("Comment", " ".join([
			*([_("Guests changed: adults {0} → {1}, children {2} → {3}.").format(was[0], now[0], was[1], now[1])]
			  if now != was else []),
			_("The total stays at {0}.").format(after) if same else _("Total changed from {0} to {1}.").format(before, after),
			*([_("Difference charged at the hotel: {0} → {1}.").format(*(money_text(doc.property, a) for a in charged))]
			  if charged else [])]))
	log_action("change_party", "Reservation", doc.name, doc.property,
	           rationale=f"Guests {was[0]}+{was[1]} → {now[0]}+{now[1]}; "
	                     + (f"price kept: {after}" if same else f"re-priced {before} → {after}")
	                     + ("; difference charged {} → {}".format(*(money_text(doc.property, a) for a in charged))
	                        if charged else ""))
