# Copyright (c) 2026, HeyKoala and contributors
# For license information, please see license.txt

"""The money on a group's bill secures the group's rooms, all of them.

Rooms booked at the desk may wait for their payment (Pending Payment). Money
taken on the group's bill belongs to no room in particular, nor what the main
room paid beyond its own advance (it pays for the group, kamra.group_money):
when it covers what the rooms were asked for, every waiting room is confirmed
and its own payment link annulled; until then none is confirmed with it, and
none is released while it is there (reservation_state.expire_holds rings the
desk instead). The main room is asked, and its link is for, the advance of all
of them.

That money also pays them. A group with a company that has credit or a main room
says who pays its rooms; any other says it by paying on its bill
(bill_pays_rooms): from then on every room's nights are billed there, by the
rules of every group whose bill pays its rooms (kamra.group_money)."""

from __future__ import annotations

import frappe
from frappe.utils import flt

from kamra.lost_race import LOST
from kamra.panel_language import kept_language

WAITING = ("Held", "Pending Payment")
ARRIVED = ("Checked In", "Checked Out")


def money_on_bill(group_booking: str | None) -> float:
	"""What came in on the group's open bill, less what was given back."""
	if not group_booking:
		return 0.0
	return round(sum(flt(p) for p in frappe.get_all(
		"Folio", filters={"group_booking": group_booking, "folio_type": "Group", "status": "Open"},
		pluck="payments_total")), 2)


def pays_rooms(group_booking: str | None) -> bool:
	"""Does this group's bill pay its rooms because money was taken on it?"""
	g = frappe.db.get_value("Group Booking", group_booking, [
		"master_reservation", "bill_pays_rooms"], as_dict=True) if group_booking else None
	return bool(g and g.bill_pays_rooms and not g.master_reservation)


def _rooms_on_bill(group_booking: str, statuses: tuple) -> list:
	"""The group's rooms in these statuses whose nights its bill pays."""
	from kamra.folio import paid_by_group
	rooms = [frappe.get_doc("Reservation", n) for n in frappe.get_all("Reservation", filters={
		"group_booking": group_booking, "status": ("in", statuses)}, pluck="name", order_by="name asc")]
	return [r for r in rooms if paid_by_group(r)]


def take_rooms(group_booking: str) -> bool:
	"""Money for the rooms came in on the bill of a group with no main room, nor a
	company that pays them: that bill does from now on. The nights already on the
	bills of those in house move to it. Nothing to do a second time, nor when the
	money only pays something else on the bill."""
	from kamra.folio import _company_pays, open_group_folio
	g = frappe.db.get_value("Group Booking", group_booking, [
		"company", "master_reservation", "bill_pays_rooms", "property"], as_dict=True)
	if not g or g.master_reservation or g.bill_pays_rooms or (
			g.company and _company_pays(g.company, "Room", g.property)) or _for_the_rooms(group_booking)[0] <= 0:
		return False
	frappe.db.set_value("Group Booking", group_booking, "bill_pays_rooms", 1)
	bill = open_group_folio(group_booking)
	bring_nights(group_booking)
	from kamra.savings import log_action
	log_action("group_bill_pays", "Group Booking", group_booking, g.property,
	           rationale=f"Money on {bill}: it pays the nights of every room of the group")
	return True


def money_came_in(folio: str) -> bool:
	"""Money was paid on a folio: in a group, it goes where it belongs, and what was
	paid on its bill confirms its rooms. Did anything change on the folios?"""
	from kamra.group_money import group_of, settle
	group = group_of(folio)
	if not group:
		return False
	row = frappe.db.get_value("Folio", folio, ["folio_type", "reservation"], as_dict=True)
	on_bill = row.folio_type == "Group"
	changed = on_bill and take_rooms(group)
	if on_bill or row.reservation == frappe.db.get_value("Group Booking", group, "master_reservation"):
		confirm_covered(group)
	return settle(group) or changed


def money_went_out(folio: str) -> bool:
	"""Money was given back from a folio: the same, the other way."""
	from kamra.group_money import group_of, settle
	group = group_of(folio)
	if group and frappe.db.get_value("Folio", folio, "folio_type") == "Group":
		let_rooms_go(group)
	return settle(group)


def let_rooms_go(group_booking: str) -> None:
	"""All the money was given back before any night was billed there: each room
	pays its own again."""
	if not pays_rooms(group_booking) or _for_the_rooms(group_booking)[0] > 0:
		return
	from kamra.folio import _ROOM_CHARGES
	bills = frappe.get_all("Folio", filters={"group_booking": group_booking, "folio_type": "Group"}, pluck="name")
	if not frappe.db.exists("Folio Charge", {
			"parent": ("in", bills or [""]), "charge_type": ("in", tuple(_ROOM_CHARGES))}):
		frappe.db.set_value("Group Booking", group_booking, "bill_pays_rooms", 0)


def bring_nights(group_booking: str) -> None:
	"""The group's bill pays its rooms from now on: the nights already on the bills
	of those in house move to it, and those billed ahead (Advance bill) of those
	still to come."""
	from kamra.folio import _ROOM_CHARGES, open_group_folio
	for res in _rooms_on_bill(group_booking, ("Checked In", "Confirmed", "Pending Payment", "Held")):
		if frappe.db.exists("Folio Charge", {"charge_type": ("in", tuple(_ROOM_CHARGES)), "parent": ("in", frappe.get_all(
				"Folio", filters={"reservation": res.name, "folio_type": "Guest", "status": "Open"}, pluck="name") or [""])}):
			_move_nights(res, open_group_folio(group_booking))


def _move_nights(res, bill: str) -> None:
	"""The room's charges on its open guest bill go to the group's, and the
	allowances on that bill with them, in proportion (none says which line it
	wrote down)."""
	from kamra.folio import _ROOM_CHARGES, move_charges, split_charge, voided_rows
	for name in frappe.get_all("Folio", filters={
			"reservation": res.name, "folio_type": "Guest", "status": "Open"}, pluck="name"):
		src = frappe.get_doc("Folio", name)
		voided = voided_rows(src)
		live = [c for c in src.charges if c.name not in voided and not c.get("reversal_of")]
		rows = [c for c in live if c.charge_type in _ROOM_CHARGES and not c.get("is_alcohol")
		        and (c.get("reservation") or res.name) == res.name]
		if not rows:
			continue
		out = sum(flt(c.amount) for c in rows)
		allowances = [c for c in live if c.charge_type == "Allowance"]
		kept = sum(flt(c.amount) for c in live if c not in rows and c not in allowances)
		share = out / (out + kept) if out > 0 and kept > 0 else 1.0
		parts = {c.name: round(-flt(c.amount) * share, 2) for c in allowances if share < 1}
		move_charges(src, frappe.get_doc("Folio", bill),
		             [c.name for c in rows] + [c.name for c in allowances if share == 1], reservation=res.name)
		for row, part in parts.items():
			if part > 0:
				split_charge(name, row, bill, amount=part, credit=True)


def deposit_state(res) -> dict:
	"""The booking's advance (api._deposit_state), with nothing left to take when
	its group's money (its bill, the main room's) holds what the group's rooms were
	asked for. The main room still to come is asked for what the group lacks of it.
	Never more than what is still to pay for the room (api._stay_balances), by its
	guest or the main room: a group's money pays some rooms in full, and a company on
	credit, others (`covered`: not paid yet, so not secured, but not asked here).
	What it received is what the booking's bill says is paid (`paid`), not only what
	is on the room's own folio; `own_due`, the part of `due` that is not the main
	room's to pay, is what is asked of this guest at the desk (checkin._deposit).
	When the platform's virtual card pays the stay, also how a payment opens
	(_with_card). A booking cancelled or a no-show secures nothing any more: `due`
	is only what it owes, as its bill says (channel_payments.over_on_card). Of the main room still to come, `expected` is
	what `due` is worked out from, the rooms it pays included (_expected_of_main)."""
	from kamra.api import _deposit_state, _stay_balances
	from kamra.channel_payments import ENDED, _own_part, asked_on_bill, over_on_card, paid_outside_shown
	from kamra.folio import paid_by_group
	from kamra.pricing import advance_amount
	state = _deposit_state(res)
	if res.status in ENDED:
		owes = _stay_balances([res.name]).get(res.name) or {}
		if owes and res.get("group_booking"):  # nor what its group's money, or the last one in, pays of its fee: as its page (78C)
			owes = {**owes, "due": min(flt(owes["due"]), flt(paid_outside_shown({res.name: owes})[res.name]["due"]))}
		return {**state, "pct": 0.0, "expected": 0.0, "due": max(0.0, over_on_card(res, owes)[1]) if owes else 0.0}
	if res.status == "Checked In" and (others := asked_on_bill(res)):  # its bill holds what others' lack: no less received (78C)
		state = {**state, "paid": round(flt(state["paid"]) + others, 2), "due": max(0.0, round(flt(state["due"]) - others, 2))}
	if not res.get("group_booking") or not paid_by_group(res):
		return _adds_up(_with_extras_to_bill(res, _said(res, _with_outside(res, _with_card(res, state)))))
	state = _of_the_group(res, state)
	asked = state.pop("asked", None)
	to_come, in_house = res.status in (*WAITING, "Confirmed"), res.status == "Checked In"
	owes = _stay_balances([res.name]).get(res.name) if to_come or in_house or state["due"] > 0 else None
	page = None  # in house, the figure of its page, «Hoy», the link and the check-out
	if in_house and owes and not owes.get("unknown"):
		shown = paid_outside_shown({res.name: owes})[res.name]
		page = max(0.0, flt(shown["due"]))
		if "group_over" not in shown:  # what is over on the group's bill pays nothing of its own (api.stay_account)
			owes = _own_part(owes)
	if owes and owes.get("source") == "group":
		state = {**state, "paid": advance_amount(res.property, flt(owes["paid"]))}
	if owes and state["due"] > 0:
		covered, by = flt(owes.get("covered")), owes.get("covered_by") or {}
		left = flt(owes["due"]) + (0.0 if by.get("company") else covered)
		due = min(state["due"], max(0.0, advance_amount(res.property, left)))
		state = {**state, "due": due, "covered": covered,
		         "own_due": min(due, flt(owes["due"])) if by.get("reservation") else due,
		         # who pays `covered`, as the page says it (api._stay_balances): «Pago» says it apart (68N-12)
		         **({"covered_by": by} if covered > 0 and by else {})}
	if asked:
		state = _expected_of_main(state, *asked)
	state = _with_outside(res, _with_card(res, state))
	return _adds_up(_with_extras_to_bill(res, _said(res, state)) if page is None else _in_house_says(res, state, page))


def _expected_of_main(state: dict, asked: float, money: float, agreed: bool) -> dict:
	"""`deposit_state` of a group's main room still to come, whose `due` is what all the rooms it pays lack: `expected` on
	that same base, or «Pago» said 528 expected and 1.056 still due, and nothing told why. `asked`, what was asked for
	them all; `money`, what the group holds of it. What of that is not in `paid` paid the others: they say it, and it is not
	expected here again, so that expected less received is still due. `agreed`: one amount for the whole group, no
	percentage. It only says it: neither what confirms the rooms nor what the web asked is read from here."""
	paid = flt(state["paid"])
	expected = max(min(asked, paid), asked - max(0.0, money - paid))
	if state["due"] > 0:  # never more than what is still to pay for them, as `due`
		expected = min(expected, paid + state["due"])
	return {**state, "expected": round(expected, 2), **({"pct": 0.0} if agreed else {})}


def _in_house_says(res, state: dict, page: float) -> dict:
	"""`deposit_state` of a room in house its group's bill pays, with `still_due`, what is still to pay of the stay, as its
	page (`page`) and the check-out say it, when that is not `due`: `due` is what is left of its advance, which the
	group's money pays, and netted what is over on the group's bill with the guest's own extras. «Pago» said 30, or 0,
	where the page, «Hoy», the link and the check-out say 40 (L69-d1-1)."""
	from kamra.channel_payments import _CENT
	from kamra.pricing import advance_amount
	still = advance_amount(res.property, page)
	return state if abs(still - flt(state["due"])) <= _CENT else {**state, "still_due": still}


def _said(res, state: dict) -> dict:
	"""`deposit_state` with `still_due`, what «Pago» says is still to pay of the stay when that is not `due`: the figure of
	its page, «Hoy» and the check-out (68N-12). `due` keeps what it was for (what secures the booking, its link, what is
	asked at the check-in, what holds it): in a group, it counts what the main room still pays of this room (`covered`),
	which this guest is not asked (`own_due`) and «Pago» says apart; of a stay the platform's virtual card pays, see
	_card_stay_says. Only when it differs from `due`: elsewhere «Pago» says `due`."""
	if "own_due" not in state:
		return _card_stay_says(res, state)
	still = min(flt(state["due"]), flt(state["own_due"]))
	return {**state, "still_due": still} if still < flt(state["due"]) else state


def _card_stay_says(res, state: dict) -> dict:
	"""`still_due` of a stay its platform's virtual card pays. In house, all that is left of the stay, as its page: `due`
	is what is left of its advance (none, with one of 0 %: «Pago» said 0 of a stay that owed 264), with money of the
	guest's own in Caja Mayor only the guest's (L68c-d4-1), and what was charged to the card beyond what it pays for
	counted in it as paid, when it goes back to the card and pays nothing of the guest's (over_on_card): of a stay cut
	short, «Pago» said 0 where its page and the check-out say 40 (review 68u2; 69B). To come, only that last one is not in
	`due`: what its advance and the extras on its bills lack without it, never more than its page says; it is the guest's
	(`guest_due`). With the extras taken for a part the advance does not ask, «Pago» said 0 where the page and the
	check-out say 15 (lote 70)."""
	from kamra.channel_payments import _CENT, _TO_COME, VIRTUAL_CARD, over_on_card, paid_outside_shown
	if res.get("ota_collect") != VIRTUAL_CARD or res.get("status") not in ("Checked In", *_TO_COME):
		return state
	from kamra.api import _stay_balance
	from kamra.folio import extras_on_bills
	from kamra.pricing import advance_amount
	money = _stay_balance(res.name)
	if money.get("unknown"):
		return state
	shown = paid_outside_shown({res.name: money})[res.name]
	over, owes = over_on_card(res, shown)
	still = max(0.0, owes if over else flt(shown["due"]))  # the page's figure (api.reservation_detail)
	if res.get("status") != "Checked In":
		if not over:
			return state
		extras = extras_on_bills([res.name]).get(res.name, 0.0)  # paid first: asked with the advance (api._deposit_state)
		still = max(0.0, still - max(0.0, flt(money["total"]) - extras - flt(state["expected"])))
	still = advance_amount(res.property, still)
	if abs(still - flt(state["due"])) <= _CENT:
		return state
	return {**state, "still_due": still, **({} if res.get("status") == "Checked In" else {"guest_due": still})}


def _with_extras_to_bill(res, state: dict) -> dict:
	"""`still_due` of a stay to come whose advance is all of its price, with the extras chosen at booking that are on no bill
	yet: the advance does not hold them (api._deposit_state) and nothing else said them, so with nothing paid «Pago» said
	200 where the page, «Hoy», the link and the check-in say 250 (72A). Of what is the guest's (`guest_due`) too: the
	platform's card does not pay them. Only when that is all there is between both figures: an advance of a part of the
	price is still that part. `due` stays what secures the booking. The first payment opens the bill and puts them on it."""
	from kamra.channel_payments import _CENT, _TO_COME, over_on_card, paid_outside_shown
	still = flt(state.get("still_due", state["due"]))
	if res.get("status") not in _TO_COME or still <= _CENT:
		return state
	from kamra.folio import extras_to_bill
	extras = extras_to_bill([res.name]).get(res.name, 0.0)
	if extras <= _CENT:
		return state
	from kamra.api import _stay_balance
	from kamra.pricing import advance_amount
	money = _stay_balance(res.name)
	if money.get("unknown"):
		return state
	shown = paid_outside_shown({res.name: money})[res.name]
	over, owes = over_on_card(res, shown)
	page = owes if over else flt(shown["due"])  # the page's figure (api.reservation_detail)
	# to the currency's advance decimals, as the rest of «Pago»
	if abs(advance_amount(res.property, page - extras) - still) > _CENT:
		return state
	page = advance_amount(res.property, page)
	return {**state, "still_due": page, **({"guest_due": round(flt(state["guest_due"]) + page - still, 2)} if "guest_due" in state else {})}


def _adds_up(state: dict) -> dict:
	"""`deposit_state` whose `expected`, less what was received, is what «Pago» says is still to pay: the advance does not
	hold the extras, and with 35 received and 215 to pay «Pago» expected 200 (71D). What its main room or a company pays
	(`covered`) is said apart, and stays in it. With nothing left to pay it is the advance, as ever; the percentage is the
	advance's, and goes when `expected` is not it. It only says it, as _expected_of_main: what confirms a booking, and what
	the web asks, is read from api._deposit_state."""
	from kamra.channel_payments import _CENT
	still, paid = flt(state.get("still_due", state["due"])), flt(state["paid"])
	if still <= _CENT:
		return state
	if flt(state.get("covered")) > _CENT:
		still = max(still, flt(state["due"]))
	expected = round(paid + still, 2)
	return state if abs(expected - flt(state["expected"])) <= _CENT else {**state, "expected": expected, "pct": 0.0}


def _with_outside(res, state: dict) -> dict:
	"""`deposit_state` of a stay to come or in house with what the desk took for it outside Kamra's bills (Caja
	Mayor) received, as its page, «Hoy» and the check-out count it (channel_payments.paid_outside_now, D-HR-172):
	asked only for what is still missing, and, with all the stay owes paid so, offered no payment (`can_take`).
	`outside`: {amount, by}, what of `paid` it is and where it was recorded, `written` and `beyond`, its amount as the desk
	wrote it and what it settles beyond that (channel_payments._written, 68N), and `over` {amount}, what is left in
	Caja beyond what the stay owes (a loose movement, 68J; channel_payments._loose_left_in_caja). Of a virtual card's stay, only its card charged
	there (`card` True): then nothing is left to charge to the card either (`card_due`), as «Por cobrar» and the check-out
	say; the guest's own money there goes back after the card is charged (D-HR-169/170) and changes nothing here."""
	from kamra.channel_payments import _CENT, paid_outside_now
	from kamra.pricing import advance_amount
	got = paid_outside_now(res, said=True)
	if not got:
		return _theirs_outside(res, state)
	if got.get("said"):  # it pays nothing more (its check-out opened): its line as the page says it, and nothing else
		# changes: what «Pago» asks is as without it. Without it, «Pago» lost the line the page still said (review 68d)
		return {**state, "outside": {"amount": 0.0, "by": got["by"], **({"card": True} if got.get("card") else {}),
		                             **{k: got[k] for k in ("written", "beyond") if got.get(k)}}}
	take = got["amount"]
	out = {**state, "paid": advance_amount(res.property, flt(state["paid"]) + take),
	       "due": max(0.0, advance_amount(res.property, flt(state["due"]) - take)),
	       "outside": {"amount": take, "by": got["by"], **({"over": got["over"]} if got.get("over") else {}),
	                   # its amount as written and what it settles beyond it, as the booking's page says (68N, _written)
	                   **{k: got[k] for k in ("written", "beyond") if got.get(k)}}}
	if "own_due" in state:
		out["own_due"] = min(out["due"], max(0.0, advance_amount(res.property, flt(state["own_due"]) - take)))
	if got.get("card"):
		out.update(card_due=0.0, guest_due=min(flt(state.get("guest_due", out["due"])), out["due"]))
		out["outside"]["card"] = True
	if got["left"] <= _CENT:
		out["can_take"] = False  # all of it is paid: nothing to record nor to send a link for
	return out


def _theirs_outside(res, state: dict) -> dict:
	"""`deposit_state` of a stay to come or in house its platform's virtual card pays, whose guest paid outside Kamra's
	bills (Caja Mayor) money of their own («No», channel_payments.guests_outside_left): it pays their own part (the tax of
	their document, the extras) by its amount, never the card, and `due` is what is still theirs to pay, the figure of
	the page's notice, the link and the check-out (D-HR-170/172; HR-553l); before arrival, that and what is left to
	charge to the card, as the page and «Hoy» tell it, and nothing to take once both are paid (`can_take`). Before,
	«Pago» did not count it there and asked for all of it again (68-K1, L67-d2-1). It pays first the extras chosen at
	booking that are on no bill yet, which the advance does not hold (api._deposit_state): what is left of them is theirs
	too, and only what is left of the money pays the rest. Taken whole off the advance, 35 of an extra of 50 paid the
	card's: 165 where the page says 215 (L69-p1-2). `outside`, what of `paid` it is and
	where it was recorded, once it pays all their part; what it has beyond goes back after the card, as the notice says."""
	from kamra.channel_payments import _CENT, _TO_COME, VIRTUAL_CARD, card_due, guests_outside_left
	if res.get("ota_collect") != VIRTUAL_CARD or res.get("status") not in ("Checked In", *_TO_COME):
		return state
	from kamra.reservation_state import paid_outside_bills_of
	got = paid_outside_bills_of([res.name]).get(res.name) or {}
	if got.get("card") is not False:
		return state
	from kamra.api import stay_account, stay_due
	from kamra.folio import extras_to_bill
	from kamra.pricing import advance_amount
	left = stay_due(res.name)
	if left is None:
		return state
	# what it has not paid yet of the bills (what it paid is on them, `paid`), its exchange rate asked for if not at hand,
	# as the check-out does: else, once it is no longer kept, «Pago» asked them again for all their part (HR-553n)
	theirs = guests_outside_left(res, ask=True)
	own = max(0.0, round(left - card_due(res.name), 2))  # theirs: all the stay owes but the card's part
	# their money pays their own part first, also when the group's bill has money over (D-HR-175): that is the group's,
	# and the check-out gives it back from that bill. Read with it (stay_account pays the room's own with it first), «Pago»
	# counted in house nothing of the resident's tax paid in Caja and said 200 paid of 220 (review 68u, 🟠 1)
	alone = stay_account(res.name, with_group=False) if res.get("group_booking") else None
	mine = max(own, round(flt(alone["due"]) - card_due(res.name), 2)) if alone else own
	take = min(theirs, mine)
	due = advance_amount(res.property, max(0.0, own - take))
	out = {**state, "paid": advance_amount(res.property, flt(state["paid"]) + take), "due": due, "guest_due": due}
	if res.get("status") != "Checked In":  # to come: the card's part is still asked, as the page says (collection)
		card = card_due(res.name)
		extras = extras_to_bill([res.name]).get(res.name, 0.0) if take > _CENT else 0.0
		more = min(due, max(0.0, extras - take))
		all_due = min(card + due, max(0.0, flt(state["due"]) - max(0.0, take - extras)) + more)
		out.update(due=advance_amount(res.property, all_due),
		           guest_due=min(due, max(flt(state.get("guest_due", due)), more, advance_amount(res.property, all_due - card))))
		if due <= _CENT and card <= _CENT:
			out["can_take"] = False  # all of it is paid: nothing to record nor to send a link for (not an advance of 0)
	on_bills = max(0.0, flt(got.get("paid")) - theirs) if got.get("amount") is not None else 0.0
	if due <= _CENT and on_bills + take > _CENT:  # not «paid in Caja Mayor: 0» when nothing of the stay was theirs (68-K1)
		out["outside"] = {"amount": round(on_bills + take, 2), "by": got.get("by"),
		                  **({"written": got["written"]} if got.get("written") else {})}  # its amount (68N)
	return out


def _with_card(res, state: dict) -> dict:
	"""`deposit_state` of a booking to come or in house whose stay the platform's virtual card
	pays, with `card_due`, what may be charged to that card now, and `guest_due`,
	what is asked of the guest: the rest of `due`, the card charged or not."""
	from kamra.channel_payments import VIRTUAL_CARD, card_due_today, guest_part
	# in house too, as the page and the check-out split it: the card's part and the guest's own (the nights the hotel
	# added, their tax, the extras), not all of it as one figure (68-K1)
	if res.get("ota_collect") != VIRTUAL_CARD or not (state["can_take"] or res.get("status") == "Checked In"):
		return state
	return {**state, "card_due": card_due_today(res),
	        "guest_due": guest_part(res, state["due"])}


def _of_the_group(res, state: dict) -> dict:
	"""`deposit_state` of a room its group's bill pays, by what the group holds. Of the main room still to come, also
	`asked`, for _expected_of_main: what was asked for all the rooms, what the group holds, and if that was agreed."""
	from kamra.pricing import advance_amount
	main, has = main_room_has(res.group_booking)
	if state["due"] <= 0 and res.name != main:
		return state
	money, short = _for_the_rooms(res.group_booking)
	money = round(money + has, 2)
	# the main room is asked for the rooms still to come: an advance secures an arrival
	asked = sum(_asked(r, main) for r in _rooms_on_bill(res.group_booking, (*WAITING, "Confirmed", *ARRIVED))
	            if res.name != main or r.status not in ARRIVED)
	agreed = flt(frappe.db.get_value("Group Booking", res.group_booking, "deposit_due"))
	less = 0 < agreed < asked
	if less:
		asked = agreed
	if res.name == main:
		lacks = round(asked - money, 2)
		return {**state, "due": advance_amount(res.property, lacks) if lacks > short else 0.0,
		        "asked": (asked, money, less)}
	return {**state, "due": 0.0} if money > 0 and round(asked - money, 2) <= short else state


def main_room_has(group_booking: str) -> tuple[str | None, float]:
	"""(the group's main room while it is still to come, what its own bill holds
	for the group): before its guest arrives, what the main room paid waits there
	(kamra.group_money), and pays for the others as the group's bill would."""
	main = frappe.db.get_value("Group Booking", group_booking, "master_reservation")
	if not main or frappe.db.get_value("Reservation", main, "status") not in (*WAITING, "Confirmed"):
		return None, 0.0
	from kamra.group_money import Position
	position = Position(group_booking)
	if not position.payer or main not in position.covered:
		return main, position.payer_has()
	# what its own bill already charged of its total (a stay fee, put on when the bill opened) and was paid from that
	# money is asked for with the rest of its total (_asked): it is the group's money too. Only what was paid: with
	# nothing paid, «Pago» asked for the booking's advance less its own cleaning (68N-12, case 3; 69B)
	paid = _paid_of_its_total(main, position.payer.name, position.held.get(main, 0.0))
	return main, max(0.0, round(position._spare(main, position.kinds) + paid, 2))


def _paid_of_its_total(reservation: str, folio: str, held: float) -> float:
	"""What a room's own bills charge, standing, of what its booking's total holds (folio.IN_BOOKING_TOTAL), as far as
	it is paid: on each bill, less what it still owes, the extras paid first (as api._deposit_state counts them). The
	security deposit `held` on `folio` pays none of it."""
	from kamra.folio import IN_BOOKING_TOTAL, NOT_VOIDED
	rows = frappe.db.sql(
		"""SELECT f.name, f.balance, SUM(fc.total) FROM `tabFolio Charge` fc JOIN `tabFolio` f ON f.name = fc.parent
		   WHERE f.reservation = %s AND f.folio_type != 'Group' AND """ + NOT_VOIDED + " AND " + IN_BOOKING_TOTAL
		+ " GROUP BY f.name, f.balance", reservation)
	return round(sum(max(0.0, flt(billed) - max(0.0, flt(balance) + (held if name == folio else 0.0)))
	                 for name, balance, billed in rows), 2)


def _asked(res, main: str | None, stay: bool = False) -> float:
	"""What a room of the group is asked to secure it (`stay`: one in house, what
	its stay still costs). The main room's own money is counted with the group's
	(main_room_has): its whole advance, then."""
	from kamra.api import _deposit_state
	if stay and res.status in ARRIVED:
		return max(0.0, flt(res.amount_after_tax) - flt(res.advance_paid))
	state = _deposit_state(res)
	return flt(state["expected"] if res.name == main else state["due"])


def lock_waiting(group_booking: str) -> None:
	"""Lock the rooms that wait, before the group's bill (a booking is always
	locked before its folio)."""
	for name in frappe.get_all("Reservation", filters={
			"group_booking": group_booking, "status": ("in", WAITING)}, pluck="name", order_by="name asc"):
		frappe.db.get_value("Reservation", name, "status", for_update=True)


def confirm_covered(group_booking: str) -> list[str]:
	"""Confirm every waiting room of the group if the money on its bill covers
	what was asked: the deposit agreed for the group (deposit_due) or, less than
	that or with none, the advance of each room that is still unpaid. A room that
	pays its own charges, or that a platform was paid for, is not the group
	bill's: it neither counts nor is confirmed. The confirmed rooms' names."""
	from kamra.api import _confirm_status
	from kamra.channel_payments import paid_there
	names = frappe.get_all("Reservation", filters={
		"group_booking": group_booking, "status": ("in", (*WAITING, "Confirmed", *ARRIVED)),
		"pays_own_charges": 0}, pluck="name", order_by="name asc")
	rooms = [r for r in (frappe.get_doc("Reservation", n) for n in names) if not paid_there(r)]
	waiting = [r for r in rooms if r.status in WAITING]
	if not waiting:
		return []
	money, short = _for_the_rooms(group_booking)
	main, has = main_room_has(group_booking)
	money = round(money + has, 2)
	asked = sum(_asked(r, main, stay=True) for r in rooms)
	agreed = flt(frappe.db.get_value("Group Booking", group_booking, "deposit_due"))
	if agreed > 0:
		asked = min(asked, agreed)
	if money <= 0 or round(asked - money, 2) > short:
		return []
	for res in waiting:
		_confirm_status(res)
	_annul_links(rooms)  # last: the gateway cannot be rolled back
	return [r.name for r in waiting]


def confirm_all_covered() -> None:
	"""The groups whose money (on the bill, or the main room's) came to cover
	their rooms some other way than a payment: a room paid its own link, or was
	cancelled."""
	for (group,) in frappe.db.sql(
			"""SELECT DISTINCT r.group_booking FROM `tabReservation` r
			   JOIN `tabGroup Booking` g ON g.name = r.group_booking
			   JOIN `tabFolio` f ON f.status = 'Open' AND f.payments_total > 0 AND (
			     (f.folio_type = 'Group' AND f.group_booking = r.group_booking)
			     OR (f.folio_type = 'Guest' AND f.reservation = g.master_reservation))
			   WHERE r.status IN %(waiting)s""", {"waiting": WAITING}):
		savepoint = "kamra_group_covered"
		frappe.db.savepoint(savepoint)
		try:
			confirm_covered(group)
		except Exception as error:
			frappe.db.rollback(save_point=savepoint)
			frappe.log_error(title="Group deposit: rooms not confirmed", message=type(error).__name__,
			                 reference_doctype="Group Booking", reference_name=group)


def _for_the_rooms(group_booking: str) -> tuple[float, float]:
	"""(what the group's open bill holds for its rooms, how much short still
	counts as paid). Security deposits are not a payment, and what else is on the
	bill (an event, a dinner) is paid first. Notes of another currency have no
	cents: paid in them it may land some short, as on a single booking."""
	from kamra.folio import _ROOM_CHARGES
	bills = frappe.get_all("Folio", filters={
		"group_booking": group_booking, "folio_type": "Group", "status": "Open"}, pluck="name") or [""]
	rows = frappe.get_all("Folio Payment", filters={
		"parenttype": "Folio", "parent": ("in", bills), "payment_kind": ("!=", "Security Deposit")},
		fields=["amount", "fx_amount", "exchange_rate"])
	other = frappe.get_all("Folio Charge", filters={
		"parenttype": "Folio", "parent": ("in", bills), "charge_type": ("not in", tuple(_ROOM_CHARGES))},
		pluck="total")
	short = max((min(flt(p.exchange_rate), 0.05) for p in rows if flt(p.fx_amount)), default=0.0)
	return round(sum(flt(p.amount) for p in rows) - max(0.0, sum(flt(t) for t in other)), 2), short


@kept_language()
def _annul_links(rooms: list) -> None:
	"""The rooms' own payment links, now that the group's bill pays them. What
	cannot be annulled is told to the desk: the guest could pay twice."""
	from kamra.api import _open_stay_links
	from kamra.localization import money_text
	from kamra.notifications import record
	from kamra.payments import LinkAlreadyPaid, annul_link
	for res in rooms:
		for link in _open_stay_links(res.name):
			amount, give_back = money_text(res.property, link["amount"]), False
			try:
				annul_link(link["link_id"], keep_hold=True)
				continue
			except LinkAlreadyPaid:
				give_back = True
				text = frappe._("The guest also paid the link of {0}, and the group's bill already covers this "
				                "room: give one of the two back.").format(amount)
			except LOST:
				raise  # the whole transaction is gone, the payment included
			except Exception:
				text = frappe._("The payment link of {0} could not be annulled: annul it on the "
				                "booking.").format(amount)
			frappe.clear_last_message()
			res.add_comment("Comment", text)
			record(res.property, "front-desk", f"{res.name}: {text}", doctype="Reservation", name=res.name,
			       route=f"/reservations?open={res.name}", to_author=give_back)
