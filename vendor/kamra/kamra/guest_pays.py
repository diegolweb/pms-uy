"""What the guest pays for a stay, as the booking's payment card («Pago de la reserva», DepositPanel) shows it.

`group_deposit.deposit_state` says what SECURES a booking: its advance, what a link asks for, what may be charged to the
platform's virtual card. The card showed those figures as if they were the guest's, so a platform's commission came off
some bookings and not others, and a web booking made longer kept saying the advance of its first night (89A). What is
shown is worked out here, from the figures the page already has (api.reservation_detail: the stay's money and who
collects it, channel_payments.collection), and only shown: nothing is charged, asked for nor confirmed by it."""

from __future__ import annotations

import frappe
from frappe.utils import flt

_CENT = 0.005
# with a room, or waiting for the payment that secures it; one on the waitlist or asked for has nothing to pay yet
SHOWN = ("Confirmed", "Pending Payment", "Held", "Checked In", "Checked Out", "Cancelled", "No Show")


def guest_pays(res, money: dict, collection: dict | None, state: dict) -> dict | None:
	"""{total, paid, left} of a stay: what its guest pays, has paid (the platform or the hotel) and still has to pay here.
	The commission a platform keeps is never taken off. `money`, as the page shows it (paid_outside_shown, its `due` never
	below 0); `collection`, channel_payments.collection; `state`, group_deposit.deposit_state. None when the bill cannot be
	worked out now, there is nothing to pay yet, or it ended and the platform collects its fee. Of a group's main room,
	`total` holds what it pays of the others. Also:
	`covered`, `covered_by`: what a company on credit, its group's main room or its group's bill ({group}) still pays of
	it: nobody paid that yet;
	`platform`: {channel, amount}, who the guest paid when booking, and how much when the platform said it (`amount` None
	otherwise). None of a stay that ended: whether the platform gave it back is not known here;
	`card`: {channel, amount, declined}, what is left to charge to the platform's virtual card, or to claim if it did not go through;
	`advance`: what is still missing of what secures the booking, when that is not all that is left;
	`ended`: a no-show or a cancelled booking: `total` is its fee."""
	from kamra.channel_payments import ENDED, PLATFORM, VIRTUAL_CARD, platform_keeps, platform_payment_lines
	if not money or money.get("unknown") or res.status not in SHOWN:
		return None
	col, ended = collection or {}, res.status in ENDED
	if ended and res.get("ota_collect") == PLATFORM:
		return None  # its fee is the platform's to charge: neither owed by the guest here nor known to be paid there
	covered, by = flt(money.get("covered")), money.get("covered_by")
	total = round(flt(money["total"]) + flt(money.get("for_others")), 2)
	paid, left = flt(money["paid"]), max(0.0, flt(money["due"]))
	if res.status in ("Checked In", "Checked Out") and res.get("group_booking"):
		from kamra.folio import paid_by_group, paid_for_group
		if paid_by_group(res):
			# its nights are on its group's bill, not on its own, which is all `money` counts: without them its stay cost
			# nothing. The last room to leave has in its figures what the group still owes, but not what it paid for it
			owes, last = flt(money.get("group_owes")) > _CENT, flt(money.get("group_part")) > _CENT
			passed = paid_for_group(res.name, paid) if owes or last else 0.0
			# what the group's company takes on credit of them nobody paid; `money` counts it already, unless the stay's own
			# company has something on credit too (api._on_credit)
			credit, counted = _group_credit(res)
			nights = passed if last else max(0.0, flt(res.amount_after_tax) - counted)
			theirs = min(nights, passed) if owes else max(0.0, nights - (credit - counted))
			total, paid = round(total + nights, 2), paid + theirs
			if nights - theirs > _CENT:
				covered, by = round(covered + nights - theirs, 2), by or {"group": True}
	card = None
	if res.get("ota_collect") == VIRTUAL_CARD:
		to_card = col.get("collector") == VIRTUAL_CARD and col.get("state") == "to_collect"
		if to_card:
			card = {"channel": res.get("channel"), "amount": flt(col["due"]), "declined": bool(col.get("card_declined"))}
			if ended:  # its bill gets the commission once the card is charged (channel_payments.guest_part)
				waits = 0.0 if platform_payment_lines(res.name) else flt(col.get("card_fee"))
				left = max(0.0, left - flt(col["due"]) - waits)
			else:
				left = flt(col.get("guest_owes"))
		paid = max(0.0, total - covered - left)
	keeps = platform_keeps(res)
	platform = None
	if not ended and (keeps or res.get("ota_collect") in (PLATFORM, VIRTUAL_CARD)):
		platform = {"channel": res.get("channel"), "amount": _paid_there(res, keeps)}
	due = flt(state.get("own_due", state.get("due")))
	return {
		"total": total, "paid": round(paid, 2), "left": round(left, 2),
		"covered": covered, "covered_by": by if covered > _CENT else None,
		"platform": platform, "card": card,
		"advance": due if state.get("can_take") and not card and _CENT < due < left - _CENT else 0.0,
		"ended": ended,
	}


def _group_credit(res) -> tuple[float, float]:
	"""(what its group's company takes on credit of a room in house or gone, how much of it the stay's money counts)."""
	from kamra.api import _guest_folio_sums
	from kamra.group_money import position_in_the_end
	position = position_in_the_end(res.group_booking)
	if not position.on_credit:
		return 0.0, 0.0
	credit = flt(position.credit_split().get(res.name))
	own = flt((_guest_folio_sums([res.name]).get(res.name) or {}).get("on_credit"))
	return credit, 0.0 if own > 0 else credit


def _paid_there(res, keeps: bool) -> float | None:
	"""What the guest paid the platform, as it said it: the price it sold or, when the guest pays the hotel, its commission
	(channel_manager._at_sale_price). Never worked out of the booking's own total, which the hotel may have changed by hand."""
	from kamra.channel_manager import sent_by_platform
	from kamra.channel_payments import _platform_total_sold
	sold = _platform_total_sold(res)
	if sold is None:
		return None
	return round(sold - flt(sent_by_platform(res).get("net")), 2) if keeps else round(sold, 2)


def with_guest_pays(res, state: dict) -> dict:
	"""`deposit_state` with `guest_pays`, for a screen that shows the card."""
	from kamra.api import _stay_balance
	from kamra.channel_payments import collection, over_on_card, paid_outside_shown
	money = _stay_balance(res.name)
	shown = paid_outside_shown({res.name: money})[res.name]
	over, owes = over_on_card(res, shown)
	return {**state, "guest_pays": guest_pays(
		res, {**shown, "due": max(0.0, owes if over else flt(shown["due"]))}, collection(res, money), state)}


def voucher_of(res) -> dict | None:
	"""The voucher of a booking, to say it by its price a night (`rate` of api.reservation_detail's nights): {code,
	percent, amount, share}: its percentage, or None when it takes a fixed amount or another part of the price than that;
	`amount`, what it takes off the stay; `share`, the part of each night it takes off. None without one."""
	from kamra.folio import _voucher_share
	share = _voucher_share(res) if res.get("voucher") else 0.0
	if not share:
		return None
	v = frappe.db.get_value("Discount Voucher", res.voucher, ["voucher_code", "discount_type", "value"], as_dict=True) or {}
	percent = flt(v.get("value")) if v.get("discount_type") == "Percent" else 0.0
	return {"code": v.get("voucher_code") or res.voucher, "amount": flt(res.discount_amount), "share": share,
	        "percent": percent if percent and abs(percent / 100 - share) < 0.0005 else None}
