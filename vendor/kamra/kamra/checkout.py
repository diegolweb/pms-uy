# Copyright (c) 2026, HeyKoala and contributors
# For license information, please see license.txt

"""What stands between a stay and its check-out.

`settlement_position` is the one place that decides what the guest owes,
what the guest is owed, and what moves to the city ledger. check_out's
guard (kamra.api._assert_settled) refuses on it; `checkout_context` shows
the desk the same numbers before anything is pressed, with a plan to clear
them through the existing writers only (add_folio_payment,
refund_security_deposit, refund_folio_payment, close_folio, the POS and
laundry endpoints, add_folio_charge for a late check-out fee).

checkout_context writes nothing. check_out posts any night not yet on the
folio before judging the balance, so the context does the same inside a
savepoint it always rolls back (as kamra.credit.checkout_credit_preview
does), and drops the after-commit work (realtime pushes, queued jobs) and
browser messages those rolled-back writes left, so opening the check-out
sheet is safe to repeat and leaves no trace.
"""

from __future__ import annotations

import re

import frappe
from frappe import _
from frappe.utils import cint, flt, getdate, nowdate

from kamra.authz import require_perm
from kamra.lost_race import ATTEMPTS, LOST, stay_property, wait_turn
from kamra.panel_language import kept_lang
from kamra.reads import short_wait, trial, undo_to

EPS = 0.009
OPEN_POS_STATUSES = ("Placed", "Confirmed", "Preparing")
OPEN_LAUNDRY_STATUSES = ("Requested", "Collected", "In Process", "Ready")


def settlement_position(reservation: str) -> dict:
	"""Every folio of the stay, sorted into the guest's side and the
	company's. The group's bill counts for the last of the rooms it pays to
	leave (_bills_of). Only the stay's Company folio, or the
	group master when the group's company has credit, goes to the city
	ledger; anything else with money on it is the guest's to settle. Of the bill of
	a group whose rooms that company does not pay, the guest settles all but what its
	rules say (`company_part`), which goes to the city ledger after. Closed folios
	count too: a bill closed with money on it is still owed.

	owed            what the guest still has to pay
	refund_due      what the guest is owed back
	to_city_ledger  [(folio, company, balance)] check-out will move
	"""
	from kamra.ledger import company_part_of

	owed = refund = 0.0
	to_city_ledger: list[tuple[str, str, float]] = []
	folios = []
	res = frappe.get_doc("Reservation", reservation)
	for f in _bills_of(res, ["name", "balance", "folio_type", "group_booking", "reservation", "status",
	                         "invoice_number", "grand_total", "payments_total"]):
		balance = round(flt(f.balance), 2)
		payer, part = company_part_of(f) if balance > EPS else (None, 0.0)
		if balance > EPS and f.reservation != reservation and f.folio_type == "Guest":
			# the fee of a room of the group that did not come: whoever takes the
			# group's bill takes it (_bills_of)
			payer, part = company_part_of({"folio_type": "Group", "group_booking": res.group_booking, "balance": balance})
		if part < balance - EPS:
			payer = None  # the guest's part first
		if payer:
			to_city_ledger.append((f.name, payer, balance))
		elif balance > EPS:
			owed += balance - part
		elif balance < -EPS:
			refund -= balance
		folios.append({**f, "balance": balance, "city_ledger_company": payer, "company_part": 0.0 if payer else part})
	return {"owed": round(owed, 2), "refund_due": round(refund, 2),
	        "to_city_ledger": to_city_ledger, "folios": folios}


def with_back_now(position: dict, now: float) -> float:
	"""`refund_due` of a settlement_position with what the guest is given back before their stay's virtual card, which did not
	go through (channel_payments.back_now): their bill, which owes the card's part, does not say it. What the group's bill
	has over goes back besides, from that bill (95B: with 100 there and 105 of theirs, it asked for 105 and then for 100)."""
	shared = sum(-f["balance"] for f in position["folios"] if f["folio_type"] == "Group" and f["balance"] < -EPS)
	return round(shared + max(flt(position["refund_due"]) - shared, flt(now)), 2)


def settle_elsewhere(reservation: str) -> list[dict]:
	"""What an app settles of this stay right before check-out posts its nights and
	judges the balance, because it was paid outside Kamra (hook
	kamra_before_check_out). check_out calls it for real; checkout_context, in its
	rolled-back savepoint, so the sheet shows the bill as check-out will find it.
	Each row: `by`, who was paid; `paid`, what it settles of the bill now; `left`,
	what was paid there over what the stay costs, as text in its own currency;
	`after_card`, of a stay its platform's virtual card pays, what of the guest's own
	money there goes back to them once the card is charged (collection's guest_refund)."""
	return [row for method in frappe.get_hooks("kamra_before_check_out") or []
	        for row in frappe.get_attr(method)(reservation) or []]


def elsewhere_notices(res, rows: list[dict], symbol: str, locale, recorded: bool = True) -> list[dict]:
	"""What the desk reads of settle_elsewhere's `rows`: what check-out records on the bill and what of the money
	paid outside Kamra goes back. Without `recorded`, only what goes back."""
	from kamra.localization import Amount

	notices = []
	for n, row in enumerate(rows):
		if recorded and flt(row.get("paid")) > EPS:
			notices.append({
				"code": f"settled_elsewhere_{n}",
				# what of it check-out records on the bill, said as that: not the movement's amount, which the booking's
				# page says (68N, L68-d-1: «Ya está pagado en Caja Mayor: US$20,00» of a movement of 200)
				"message": _("Of what was paid in {0}, check-out records {1}{2:,.2f} on the bill.").format(
					row["by"], symbol, Amount(row["paid"], locale))})
		if row.get("left"):
			said = [_("{0} more than this stay costs was paid in {1}. "
			          "It is not given back automatically.").format(row["left"], row["by"])]
			said += [_("This includes {0} still in credit on the bill of {1}: give it back only once.").format(
				f"{symbol}{Amount(amount, locale):,.2f}", guest) for guest, amount in row.get("in_credit") or ()]
			notices.append({"code": f"settled_left_{n}", "message": " ".join(said)})
		if row.get("after_card"):  # the guest's own money there, beyond their part: once the virtual card is charged
			notices.append({
				"code": f"settled_after_card_{n}",
				"message": (_("The virtual card is charged already: {0} of what was paid in {1} goes back to the guest. "
				              "It is not given back automatically.") if row.get("card_charged") else
				            _("{0} of what was paid in {1} goes back to the guest once the virtual card is charged. "
				              "It is not given back automatically.")).format(row["after_card"], row["by"])})
		if row.get("card_back"):  # what the platform's virtual card brought there over its part now: back to that card
			notices.append({
				"code": f"settled_card_back_{n}",
				"message": _("{0} of what the virtual card paid in {1} is more than its part of this stay: it goes back "
				             "to the virtual card of {2}, not to the guest. It is not given back automatically.").format(
					row["card_back"], row["by"], res.get("channel") or "OTA")})
	return notices


def to_give_back(res, rows: list[dict]) -> list[str]:
	"""What is still to be given back outside Kamra of a stay that just left, as the check-out sheet says it: for
	who checks several out at once and reads no sheet."""
	if not rows:
		return []
	from kamra.localization import money_locale, pack_for

	symbol = pack_for(res.property).locale(frappe.get_cached_doc("Property", res.property)).get("currency_symbol", "")
	return [n["message"] for n in elsewhere_notices(res, rows, symbol, money_locale(res.property), recorded=False)]


@require_perm("Reservation", "check_in_out")
def settle_and_check_out(reservation: str) -> dict:
	"""check_out without its sheet (several at once from Today, the end of day, a whole group, the automatic one):
	what the sheet settles when it opens is settled first (hook kamra_before_auto_check_out). In a savepoint of its
	own: a stay that is refused keeps nothing of it."""
	from kamra.api import check_out

	frappe.db.savepoint("kamra_settle_check_out")
	try:
		for method in frappe.get_hooks("kamra_before_auto_check_out") or []:
			frappe.get_attr(method)(reservation)
		return check_out(reservation)
	except LOST:
		raise  # the whole transaction is gone, the savepoint with it
	except Exception:
		frappe.db.rollback(save_point="kamra_settle_check_out")
		raise


def close_settled_bills(res) -> None:
	"""The stay's own bills with charges on them and nothing owed either way, closed as the guest leaves
	(check_out's `close_bills`); never its group's. No money moves, so no till is asked for. One that cannot be
	closed stays open and is logged: the guest has left all the same."""
	from kamra.api import _close_folio
	from kamra.privacy import guest_traceback

	if not frappe.has_permission("Folio", "bill", ignore_share_permissions=True):
		return
	for f in frappe.get_all("Folio", filters={"reservation": res.name, "folio_type": ("!=", "Group"), "status": "Open"},
	                        fields=["name", "balance"], order_by="creation asc"):
		if abs(flt(f.balance)) > EPS or not frappe.db.exists("Folio Charge", {"parenttype": "Folio", "parent": f.name}):
			continue
		said = len(frappe.local.message_log or [])
		frappe.db.savepoint("kamra_close_bill")
		try:
			_close_folio(f.name, res.property)
		except frappe.QueryDeadlockError:
			raise  # the check-out went with it: the whole of it again (retry_lost_race)
		except Exception:  # one that waited too long too: the database drops only what waited
			frappe.db.rollback(save_point="kamra_close_bill")
			del frappe.local.message_log[said:]
			frappe.log_error(title=f"Bill left open at check-out: {f.name}", message=guest_traceback(res))


def _bills_of(res, fields: list) -> list:
	"""The folios settled when this stay leaves. The bill of its group, and the fees
	of its rooms that did not come that nobody paid, are for the last of the rooms
	with something on it (Position.last), never for the one it hangs from;
	but what a company with credit owes on it so far goes to the city ledger with
	that one too."""
	from kamra.group_money import settled_with
	from kamra.ledger import company_part_of
	fields = list({*fields, "name", "folio_type", "group_booking", "reservation", "balance"})
	rows = frappe.get_all("Folio", filters={"reservation": res.name}, fields=fields, order_by="creation asc")
	if not res.get("group_booking"):
		return rows
	if settled_with(res):
		from kamra.group_money import fees_left
		return [f for f in rows if f.folio_type != "Group"] + frappe.get_all(
			"Folio", filters={"group_booking": res.group_booking, "folio_type": "Group"},
			fields=fields, order_by="creation asc") + fees_left(res, fields)
	return [f for f in rows if f.folio_type != "Group" or not f.group_booking or (
		flt(f.balance) > EPS and company_part_of(f)[1] >= flt(f.balance) - EPS and not frappe.db.get_value(
			"Group Booking", f.group_booking, "master_reservation"))]


def _plain(msg) -> str:
	"""A server message without its HTML."""
	return re.sub(r"<[^>]+>", "", str(msg or "")).strip()


class _NoTrace:
	"""Roll back to a savepoint and forget what the rolled-back writes
	queued: after-commit callbacks (realtime, enqueue_after_commit), the
	realtime log and any message a caught refusal left for the browser."""

	def __init__(self, name: str):
		self.name, self._trial = name, trial()

	def __enter__(self):
		db = frappe.db
		self._after = list(db.after_commit._functions)
		self._before = list(db.before_commit._functions)
		self._had_rt = hasattr(frappe.local, "_realtime_log")
		self._rt = list(getattr(frappe.local, "_realtime_log", None) or [])
		self._msgs = len(getattr(frappe.local, "message_log", None) or [])
		self._writes = db.transaction_writes
		db.savepoint(self.name)
		self._trial.__enter__()
		return self

	def __exit__(self, *exc):
		self._trial.__exit__(None, None, None)
		db = frappe.db
		lost = False
		try:
			undo_to(self.name, self._writes)
		except Exception:
			# the savepoint is gone: the database already rolled the whole
			# transaction back (a deadlock with another request). Nothing of
			# ours is left to undo, but what was read since is not the
			# snapshot we meant to show: start clean and say so.
			db.rollback()
			lost = True
		db.after_commit._functions.clear()
		db.after_commit._functions.extend(self._after)
		db.before_commit._functions.clear()
		db.before_commit._functions.extend(self._before)
		if self._had_rt:
			frappe.local._realtime_log = self._rt
		elif hasattr(frappe.local, "_realtime_log"):
			del frappe.local._realtime_log
		log = getattr(frappe.local, "message_log", None)
		if log is not None:
			del log[self._msgs:]
		if lost:
			raise SnapshotLost(self.name)
		return False


class SnapshotLost(frappe.QueryDeadlockError):
	"""The database dropped the transaction under a _NoTrace block: like any
	lost race, whoever may start over does (kamra.lost_race)."""


def _modes(property: str) -> list[str]:
	from kamra.localization import pack_for, payment_modes
	return payment_modes(pack_for(property))


def _outlet_modes(property: str) -> list[str]:
	"""What pos.pay_order accepts here."""
	from kamra.localization import outlet_payment_modes, pack_for
	return outlet_payment_modes(pack_for(property))


def _main_mode(payments, modes: list[str]) -> str | None:
	"""The mode most of the money came in by (what a refund goes back by).
	A security deposit goes back through its own refund, by its own mode."""
	by_mode: dict[str, float] = {}
	for p in payments:
		if flt(p.amount) > 0 and p.mode in modes and \
				p.payment_kind != "Security Deposit":
			by_mode[p.mode] = by_mode.get(p.mode, 0.0) + flt(p.amount)
	return max(by_mode, key=by_mode.get) if by_mode else None


def _refund_sources(res, doc, guests, cards_of=()) -> tuple[list, list]:
	"""For a stay the platform's virtual card pays, the payments a refund is set
	against, newest first, as [(payment line, what is left of it, mode)]: the
	guest's (their part of each, channel_payments.paid_by_the_guest) and the
	card's (what check-out took as the card's, and the payments named in `cards_of`). Set against nothing, a refund
	would take the newest payment of its mode, maybe the card's: the guest's
	refund receipt would cite the charge to the platform. Nor the lines an app wrote for its record of the card charged
	outside Kamra's bills (`lines`, hook kamra_paid_outside_bills_of): that money is the platform's sale the card paid
	there and the tax on it, never the guest's. Set against such a line, the next check-out wrote it again and, with
	the guest's money given back, did not let the stay leave («the guest is owed», 68N). ([], []) otherwise."""
	from kamra.channel_payments import VIRTUAL_CARD, is_virtual_card_payment
	if res.get("ota_collect") != VIRTUAL_CARD:
		return [], []
	from kamra.api import _left_of_payment
	from kamra.reservation_state import paid_outside_bills_of
	app = (paid_outside_bills_of([res.name]).get(res.name) or {}).get("lines") or ""
	theirs, cards = [], []
	for p, guest in zip(doc.payments, guests, strict=True):
		if flt(p.amount) <= 0 or p.payment_kind == "Security Deposit" \
				or p.mode in ("OTA Prepaid", "Company Credit"):
			continue
		left = _left_of_payment(doc, p)
		mode = "Cash" if p.mode == "Foreign Cash" else p.mode
		if is_virtual_card_payment(p) or p.name in cards_of:
			cards.append((p.name, left, mode))
		elif guest.amount > 0 and not (app and (p.get("idempotency_key") or "").startswith(app)):
			theirs.append((p.name, round(min(left, guest.amount), 2), mode))
	return ([x for x in theirs[::-1] if x[1] > EPS], [x for x in cards[::-1] if x[1] > EPS])


def _set_against(amount: float, sources: list, row: dict) -> list[dict]:
	"""`row` for `amount`, one per payment of `sources` it gives back (each
	with its payment_row and mode); what they do not hold, on its own."""
	out = []
	for name, left, mode in sources:
		part = round(min(amount, left), 2)
		if part > EPS:
			out.append({**row, "amount": part, "payment_row": name, "mode": mode})
			amount = round(amount - part, 2)
		if amount <= EPS:
			return out
	return [*out, {**row, "amount": amount}] if amount > EPS else out


def _fallback_mode(modes: list[str]) -> str:
	return "Cash" if "Cash" in modes else (modes[0] if modes else "Cash")


def _till(property: str) -> dict:
	"""The caller's till (kamra.cashier.till_state): open, or not needed at
	this property, or closed with whether this user may open it here."""
	from kamra.cashier import till_state
	return till_state(property)


# who check_out lets through (kamra.api.check_out), admins aside
CHECKOUT_ROLES = ("Front Desk", "Night Auditor", "Kamra Agent")


def _can_check_out() -> bool:
	from kamra.authz import ADMIN
	return frappe.session.user == "Administrator" or bool(
		(set(CHECKOUT_ROLES) | set(ADMIN)) & set(frappe.get_roles()))


def _companions(res) -> list[dict]:
	if not res.get("group_booking"):
		return []
	out = []
	for m in frappe.get_all(
			"Reservation",
			filters={"group_booking": res.group_booking, "status": "Checked In",
			         "name": ("!=", res.name)},
			fields=["name", "guest_name", "room", "check_out_date"],
			order_by="room asc"):
		out.append({
			"name": m.name, "guest_name": m.guest_name,
			"room_number": frappe.db.get_value("Room", m.room, "room_number")
			if m.room else None,
			"check_out_date": str(m.check_out_date)})
	return out


def _has_role(roles) -> bool:
	from kamra.authz import ADMIN
	return frappe.session.user == "Administrator" or bool(
		(set(roles) | set(ADMIN)) & set(frappe.get_roles()))


def _pending_bills(res, modes: list[str]) -> list[dict]:
	"""Bills for this stay that are not on its folio yet: restaurant and
	room-service orders still open, laundry not delivered. Each says what
	the desk can do about it, through the bill's own endpoints:

	  POS order   post to the room (pos.deliver_order) or pay at the outlet
	              (pos.pay_order)
	  laundry     a bag still at the laundry moves on to Ready
	              (laundry.laundry_status), then is handed back and billed
	              (laundry.return_items + deliver_laundry); a pickup that
	              was only requested has nothing to bill yet

	A billable one stops the check-out (assert_no_open_bills): left open, it
	was billed to the departed stay later and never collected."""
	from kamra.laundry import LAUNDRY_ROLES
	from kamra.pos import POS_ROLES, _bill_tax
	out = []
	if frappe.db.exists("DocType", "POS Order"):
		can_pos = _has_role(POS_ROLES)
		for o in frappe.get_all(
				"POS Order",
				filters={"reservation": res.name,
				         "status": ("in", OPEN_POS_STATUSES),
				         "posted_to_folio": 0, "paid": 0},
				fields=["name", "outlet", "status", "order_total", "nc"],
				order_by="creation asc"):
			out.append({
				"kind": "pos", "name": o.name,
				"label": (frappe.db.get_value("POS Outlet", o.outlet, "outlet_name")
				          if o.outlet else None) or _("Restaurant"),
				"status": o.status,
				"amount": round(flt(o.order_total) + _bill_tax(o)[1], 2),
				"complimentary": bool(o.nc),
				"can_act": can_pos,
				"can_post_to_room": can_pos,
				"can_mark_ready": False,
				"billable": not o.nc,
				"pay_modes": [] if (o.nc or not can_pos)
				else _outlet_modes(res.property),
				"hint": _("Not on the bill yet. Post it to the room, or the guest pays "
				          "for it at the outlet."),
				"act_roles": list(POS_ROLES[:2])})
	if frappe.db.exists("DocType", "Laundry Order"):
		can_laundry = _has_role(LAUNDRY_ROLES)
		for o in frappe.get_all(
				"Laundry Order",
				filters={"reservation": res.name, "order_type": "Guest",
				         "status": ("in", OPEN_LAUNDRY_STATUSES)},
				fields=["name", "status", "total", "complimentary"],
				order_by="creation asc"):
			items = frappe.get_all(
				"Laundry Order Item", filters={"parent": o.name},
				fields=["name", "item_name", "qty", "returned_qty"],
				order_by="idx asc") if o.status != "Requested" else []
			missing = sum(max(int(flt(i.qty)) - int(flt(i.returned_qty)), 0)
			              for i in items)
			if o.status == "Requested":
				hint = _("Pickup requested, nothing collected yet: there is nothing "
				         "to bill.")
			elif o.status == "Ready":
				hint = _("Back from the laundry. Hand it to the guest and post it "
				         "to the room.")
			else:
				hint = _("Still at the laundry ({0}). It can be billed once it is "
				         "back: when the bag is at the desk, mark it ready, then "
				         "post it to the room.").format(
					_(o.status, context="laundry status"))
			out.append({
				"kind": "laundry", "name": o.name, "label": _("Laundry"),
				"status": o.status, "amount": round(flt(o.total), 2),
				"complimentary": bool(o.complimentary),
				"can_act": can_laundry,
				# delivery bills the stay; a bag still being washed can't go
				"can_post_to_room": can_laundry and o.status == "Ready",
				"can_mark_ready": can_laundry and o.status in ("Collected", "In Process"),
				"billable": o.status != "Requested" and not o.complimentary
				and flt(o.total) > 0,
				"pieces_missing": missing,
				"items": [{"row": i.name, "item_name": i.item_name,
				           "qty": int(flt(i.qty))} for i in items],
				"pay_modes": [],
				"hint": hint,
				"act_roles": ["Front Desk", "Housekeeping"]})
	return out


def _open_bills_message(bills: list[dict]) -> str:
	return _("{0} bill(s) for this stay are not on the guest's bill yet: {1}. "
	         "Post them to the room or settle them before check-out.").format(
		len(bills), ", ".join(f"{_(b['label'])} {b['name']} ({_(b['status'])})"
		                      for b in bills))


def assert_no_open_bills(res) -> None:
	"""Refuse a check-out while laundry or a restaurant bill for the stay is
	still open: the one write path, so the desk, the agent and REST all stop."""
	open_bills = [b for b in _pending_bills(res, []) if b["billable"]]
	if open_bills:
		frappe.throw(_open_bills_message(open_bills), title=_("Bills still open"))


def _late_checkout(res, prop, folio_rows) -> dict | None:
	"""Is the guest leaving after the property's check-out time? The fee is
	the desk's to enter (Kamra has no late-fee tariff): the dialog offers a
	Late Checkout charge line and never suggests an amount."""
	if res.status != "Checked In" or res.get("is_day_use"):
		return None
	cutoff = prop.get("checkout_time")
	if not cutoff:
		return None
	from kamra.no_show import property_now
	now = property_now(res.property)
	due_date = getdate(res.check_out_date)
	cutoff_s = str(cutoff)[:5]
	late = now.date() > due_date or (
		now.date() == due_date and now.strftime("%H:%M") > cutoff_s)
	if not late and not res.get("late_checkout"):
		return None
	names = [f["folio"] for f in folio_rows]
	charged = bool(names) and bool(frappe.db.exists(
		"Folio Charge", {"parent": ("in", names), "charge_type": "Late Checkout"}))
	room_rate = frappe.get_all(
		"Folio Charge",
		filters={"parent": ("in", names), "charge_type": "Room"} if names
		else {"name": ""},
		fields=["gst_rate"], order_by="posting_date desc", limit=1)
	guest = next((f["folio"] for f in folio_rows
	              if f["folio_type"] == "Guest" and f["status"] == "Open"), None)
	return {"checkout_time": cutoff_s, "now": now.strftime("%H:%M"),
	        "late": late, "requested": bool(res.get("late_checkout")),
	        "already_charged": charged, "folio": guest,
	        "tax_rate": flt(room_rate[0].gst_rate) if room_rate else 0.0}


def checkout_context(reservation: str) -> dict:
	"""checkout_context below, worked out again when another request
	deadlocked it (the database then drops the whole transaction, savepoint
	included); the desk sees the bill, not a server error. Never for a caller
	that had written something: that is lost too, so its request must fail."""
	nothing_written = not frappe.db.transaction_writes
	for attempt in range(1, ATTEMPTS + 1):
		try:
			if attempt > 1:
				wait_turn(stay_property(reservation))  # behind whoever is checking out or booking, not in between
			return _checkout_context(reservation)
		except LOST as e:
			if not nothing_written:
				raise
			frappe.db.rollback()
			if isinstance(e, frappe.QueryTimeoutError):
				break  # it waited as long as the database lets it
			short_wait(attempt)
	frappe.throw(_("The bill of this booking is being updated: try again in a minute."))


def _checkout_context(reservation: str) -> dict:
	"""Everything the guided check-out needs, computed without changing
	anything (see the module docstring): folios with their lines and
	invoices, pending bills, a late check-out, the money plan (collect /
	refund, a held deposit through its own path), the city-ledger moves and
	their credit check, and every refusal check-out would give (`blockers`,
	each tied to the step it belongs to)."""
	from kamra.authz import assert_property_access
	from kamra.channel_payments import (
		back_now, card_asks, card_declined, card_due, card_paid_over, outside_asks, paid_by_the_guest)
	from kamra.localization import Amount, money_locale, pack_for
	from kamra.sop import group_for_charge

	res = frappe.get_doc("Reservation", reservation)
	assert_property_access(res.property)
	prop = frappe.get_cached_doc("Property", res.property)
	symbol = pack_for(res.property).locale(prop).get("currency_symbol", "")
	# the sentences below write money as the screen around them does (US$45,31 in Uruguay)
	locale = money_locale(res.property)
	modes = _modes(res.property)
	in_house = res.status == "Checked In"
	blockers: list[dict] = []
	notices: list[dict] = []
	groups: dict[str, dict] = {}

	# What is already on the folio today (before the remaining-nights
	# preview). Front desk often sees ~4k on Folio View vs ~7k here - the
	# gap is usually an unposted room night that check-out will add.
	posted_charge_names: set[str] = set()
	posted_charges = 0.0
	from kamra.folio import paid_by_group, shown_line_totals
	from kamra.group_money import settled_with
	group_pays = paid_by_group(res)
	last_of_group = settled_with(res)
	for f0 in _bills_of(res, ["name", "grand_total"]):
		posted_charges += flt(f0.grand_total)
		for n in frappe.get_all(
				"Folio Charge", filters={"parent": f0.name}, pluck="name"):
			posted_charge_names.add(n)
	posted_charges = round(posted_charges, 2)
	folio_rows: list[dict] = []
	will_post_lines: list[dict] = []
	early = early_departure_plan(res)
	if res.get("booked_check_out_date") and in_house:
		# already shortened: the step shows what was done
		early = {"applied": True, "booked_check_out": str(res.booked_check_out_date),
		         "new_check_out": str(res.check_out_date),
		         "reason": res.get("early_departure_reason") or ""}
	elif early and early["policy"] != "All Nights":
		blockers.append({
			"code": "early_departure", "step": "early",
			"message": _("Leaving {0} night(s) early: shorten the stay before "
			             "settling the bill.").format(early["unused_nights"])})

	with _NoTrace("kamra_checkout_ctx"):
		nights_error, elsewhere = None, []
		if in_house:
			from kamra.folio import post_remaining_nights
			from kamra.group_money import main_leaves
			elsewhere = settle_elsewhere(res.name)
			writes = frappe.db.transaction_writes
			frappe.db.savepoint("kamra_checkout_nights")
			try:
				post_remaining_nights(res)
				main_leaves(res)  # what it has for the others of its group is theirs, not to give back
			except LOST:
				raise  # not the folio's fault: try the whole context again
			except Exception as e:
				undo_to("kamra_checkout_nights", writes)
				nights_error = _plain(e) or _("The remaining nights could not be posted.")
		pos = settlement_position(res.name)
		from kamra.channel_payments import asked_on_bill
		for_others = asked_on_bill(res)
		folio_rows = []
		will_post_lines = []
		display = list(pos["folios"])
		if res.get("group_booking"):
			# the group's master bill, shown for reference: it belongs to the
			# group and is settled with the group, not by this stay
			seen = {f["name"] for f in display}
			for m in frappe.get_all(
					"Folio", filters={"group_booking": res.group_booking,
					                  "folio_type": "Group"},
					fields=["name", "balance", "folio_type", "status",
					        "invoice_number", "grand_total", "payments_total",
					        "reservation", "group_booking"]):
				if m.name not in seen:
					display.append({**m, "balance": round(flt(m.balance), 2),
					                "city_ledger_company": None, "_group_only": True})
		for f in display:
			doc = frappe.get_doc("Folio", f["name"])
			received = sum(flt(p.amount) for p in doc.payments if flt(p.amount) > 0)
			refunded = -sum(flt(p.amount) for p in doc.payments if flt(p.amount) < 0)
			lines = []
			# each line as the bill's total rounds it: the nights add up to what is charged (L67-p-2)
			shown = shown_line_totals(doc)
			for c in doc.charges or []:
				grp = group_for_charge(c.charge_type, c.description or "")
				posts_at = c.name not in posted_charge_names
				line = {"name": c.name, "charge_type": c.charge_type,
				        "description": c.description,
				        "posting_date": str(c.posting_date or ""),
				        "amount": flt(c.amount), "gst_amount": round(shown[c.name] - flt(c.amount), 6),
				        "is_alcohol": 1 if c.get("is_alcohol") else 0,
				        "group": grp, "folio": doc.name,
				        "folio_type": doc.folio_type or "Guest",
				        "posts_at_checkout": posts_at}
				lines.append(line)
				if posts_at and not f.get("_group_only"):
					will_post_lines.append(line)
				if not f.get("_group_only"):
					g = groups.setdefault(grp, {"group": grp, "amount": 0.0,
					                            "count": 0, "lines": []})
					g["amount"] = round(g["amount"] + line["amount"] + line["gst_amount"], 2)
					g["count"] += 1
					g["lines"].append(line)
			company = f.get("city_ledger_company")
			folio_rows.append({
				"folio": doc.name, "name": doc.name,
				"folio_type": doc.folio_type or "Guest",
				"status": doc.status or "Open",
				"invoice_number": doc.invoice_number,
				"balance": f["balance"],
				"company_part": flt(f.get("company_part")),
				"grand_total": round(flt(doc.grand_total), 2),
				"paid_total": round(flt(doc.payments_total), 2),
				"refundable": round(max(received - refunded, 0.0), 2),
				"city_ledger_company": company,
				"city_ledger_company_name": (
					frappe.db.get_value("Corporate Account", company, "company_name")
					if company else None),
				"can_city_ledger": bool(company),
				"side": "group" if f.get("_group_only")
				else ("company" if company else "guest"),
				"has_charges": bool(doc.charges),
				"main_mode": _main_mode(guests := paid_by_the_guest(res, doc.payments), modes),
				# what check-out took as the virtual card's beyond what the card pays
				# for goes back to the card, by the mode it came in
				"card_over": card_paid_over(res, doc.payments),
				"card_mode": _main_mode([frappe._dict(p, amount=p.card) for p in guests], modes),
				"sources": _refund_sources(res, doc, guests),
				"charges": lines,
			})
		from kamra.deposit import deposit_state
		deposit = deposit_state(res)
		credit = None
		if in_house and not nights_error and pos["to_city_ledger"]:
			from kamra.credit import (_for_ui, can_override,
			                          checkout_credit_checks, credit_policy)
			checks = [_for_ui(c) for c in checkout_credit_checks(res.name)]
			credit = {"policy": credit_policy(res.property), "checks": checks,
			          "ok": all(c["ok"] for c in checks),
			          "blocked": any(c["blocked"] for c in checks),
			          "can_override": can_override()}
		late = _late_checkout(res, prop, folio_rows) if not nights_error else None
		# what an app settles may charge the virtual card too: what is left of it, with that counted
		card_left = card_due(res.name) if elsewhere and res.get("ota_collect") == "Virtual card" else None

	pending = _pending_bills(res, modes) if in_house else []
	own = [f for f in folio_rows if f["side"] != "group"]

	if not in_house:
		blockers.append({
			"code": "not_in_house", "step": "review",
			"message": _("This stay is {0}, so there is nothing to check out.")
			.format(_(res.status, context="reservation status").lower())})
	if nights_error:
		closed = [f for f in own if f["status"] == "Closed" and f["side"] == "guest"]
		msg = _("Check-out posts the remaining nights first, and that failed: {0}"
		        ).format(nights_error)
		if closed:
			msg += " " + _("The folio was invoiced before every night was posted. "
			               "Open it and cancel the invoice, then check out.")
		blockers.append({"code": "nights_not_posted", "step": "review",
		                 "folio": closed[0]["folio"] if closed else None,
		                 "message": msg})

	# --- the money plan: guest side only, through the existing writers ------
	collect: list[dict] = []
	refunds: list[dict] = []
	held = flt(deposit.get("held"))
	dep_folio = deposit.get("folio")
	# the platform's virtual card is charged its whole part first, on the guest's open bill, whatever
	# the guest paid there: what they paid over their own part goes back to them after, against their
	# payment (a guest who paid a night the hotel added and left without using it, HR-461g)
	card, card_folio, netted, declined = 0.0, None, 0.0, 0.0
	# a card payment taken without the virtual card's mark is asked whose it was (card_asks): till it is
	# answered, on the booking, nothing is charged to the card nor given back, and the stay does not check out
	asks = card_asks(res) + outside_asks(res) if res.get("ota_collect") == "Virtual card" and in_house else []
	if asks:
		blockers.append({"code": "virtual_card_ask", "step": "review",
		                 "message": _("Answer first, on the booking, whose card the payment was.")})
	elif res.get("ota_collect") == "Virtual card" and in_house:
		card = card_due(res.name) if card_left is None else card_left
		if card > EPS and card_declined(res):
			# the desk said the card did not go through (HR-557b, D-HR-171): it is not charged here, its part stays on
			# the bill to be claimed from the platform, and the guest pays only their own
			declined, card = card, 0.0
		elif card > EPS:
			card_folio = next((f["folio"] for f in own if f["side"] == "guest" and f["status"] != "Closed"), None)
	uncut = declined  # what of the guest's bill is the card's that did not go through: not to collect here
	for f in own:
		if f["side"] != "guest":
			continue
		if f["folio"] == card_folio:
			collect.append({"folio": f["folio"], "folio_type": f["folio_type"],
			                "amount": round(max(f["balance"], card), 2), "invoiced": False})
		elif f["card_over"] > EPS and f["balance"] + f["card_over"] > EPS and f["status"] != "Closed":
			# the virtual card was charged more than it pays for, and the guest owes their own: the guest
			# pays all of theirs and what is over goes back to the card, not netted against it
			collect.append({"folio": f["folio"], "folio_type": f["folio_type"],
			                "amount": round(f["balance"] + f["card_over"], 2), "invoiced": False})
			if f["balance"] < -EPS:
				netted += round(f["balance"] + f["card_over"], 2)
			refunds += _set_against(f["card_over"], f["sources"][1], {
				"kind": "virtual_card", "folio": f["folio"],
				"folio_type": f["folio_type"], "source": "virtual_card",
				"mode": f["card_mode"] or f["main_mode"] or _fallback_mode(modes)})
		elif f["balance"] > EPS:
			amount = round(f["balance"] - f["company_part"], 2)
			cut = min(uncut, max(0.0, amount)) if f["status"] != "Closed" else 0.0
			uncut = round(uncut - cut, 2)
			if amount - cut > EPS:
				collect.append({"folio": f["folio"], "folio_type": f["folio_type"],
				                "amount": round(amount - cut, 2), "invoiced": f["status"] == "Closed"})
		elif f["balance"] < -EPS:
			due = -f["balance"]
			if f["status"] == "Closed":
				blockers.append({
					"code": "refund_on_invoiced_folio", "step": "settle",
					"folio": f["folio"],
					"message": _("{0}{1:,.2f} is owed back on folio {2}, which is "
					             "already invoiced ({3}). A refund needs the invoice "
					             "cancelled first: open the folio.").format(
						symbol, Amount(due, locale), f["folio"], f["invoice_number"] or "")})
				continue
			from_deposit = 0.0
			if f["folio"] == dep_folio and held > EPS:
				from_deposit = round(min(held, due - f["card_over"]), 2)  # what is over on the card is not the deposit
				if from_deposit > EPS:
					refunds.append({
						"kind": "deposit", "folio": f["folio"],
						"folio_type": f["folio_type"], "amount": from_deposit,
						"source": "security_deposit",
						"mode": _deposit_mode(f["folio"], modes) or f["main_mode"]
						or _fallback_mode(modes)})
			rest = round(due - from_deposit, 2)
			if rest > EPS:
				avail = round(f["refundable"] - from_deposit, 2)
				amount = round(min(rest, max(avail, 0.0)), 2)
				to_card = round(min(amount, f["card_over"]), 2)
				theirs, cards = f["sources"]
				if amount - to_card > EPS:
					refunds += _set_against(round(amount - to_card, 2), theirs, {
						"kind": "folio", "folio": f["folio"],
						"folio_type": f["folio_type"], "source": "overpayment",
						"mode": f["main_mode"] or _fallback_mode(modes)})
				if to_card > EPS:
					refunds += _set_against(to_card, cards, {
						"kind": "virtual_card", "folio": f["folio"],
						"folio_type": f["folio_type"], "source": "virtual_card",
						"mode": f["card_mode"] or f["main_mode"] or _fallback_mode(modes)})
				if rest - amount > EPS:
					blockers.append({
						"code": "refund_exceeds_collected", "step": "settle",
						"folio": f["folio"],
						"message": _("Folio {0} shows {1}{2:,.2f} in the guest's "
						             "favour but only {1}{3:,.2f} was collected on it, "
						             "so it can't all be refunded. Open the folio and "
						             "correct it (move a charge or a payment).").format(
							f["folio"], symbol, Amount(rest, locale), Amount(max(avail, 0.0), locale))})

	if declined and (back := back_now(res.name)) and (bill := next(
			(f for f in own if f["side"] == "guest" and f["status"] != "Closed" and f["sources"][0]), None)):
		# what the guest paid for a person who does not come goes back before they leave: the bill, which owes the card's
		# part, does not say it; what the group's bill has over goes back from that bill, besides (with_back_now)
		apart = [r for r in refunds if r["kind"] != "folio" or r["folio_type"] == "Group"]
		back = max(back, round(sum(r["amount"] for r in refunds if r not in apart), 2))
		refunds = apart + _set_against(back, bill["sources"][0], {
			"kind": "folio", "folio": bill["folio"], "folio_type": bill["folio_type"], "source": "overpayment",
			"mode": bill["main_mode"] or _fallback_mode(modes)})
	if asks:  # whose the bill's money is waits for the answer: only the security deposit, the guest's
		refunds = [r for r in refunds if r["kind"] == "deposit"]
	if held > EPS and in_house and not any(r["kind"] == "deposit" for r in refunds):
		notices.append({
			"code": "deposit_applied",
			"message": _("The security deposit of {0}{1:,.2f} still held counts "
			             "toward the bill; check-out records it as applied.")
			.format(symbol, Amount(held, locale))})
	companions = _companions(res)
	if res.get("group_booking"):
		notices.append({
			"code": "group",
			"message": _("Part of a group. This checks out this room only; {0} "
			             "other room(s) of the group are still in house.")
			.format(len(companions))})
	if group_pays or (last_of_group and any(f["folio_type"] == "Group" for f in own)):
		notices.append({
			"code": "group_bill",
			"message": _("The last room of the group: the group's bill is settled here.") if last_of_group
			else _("The group's bill pays this room. It is settled when its last room leaves.")})

	notices += elsewhere_notices(res, elsewhere, symbol, locale)

	virtual_card = None
	if card_folio:
		from kamra.localization import pack_for, virtual_card_payment_mode
		# the collect step takes it on its own line, marked as the card's
		# (channel_payments.VIRTUAL_CARD_KEY), by a card mode
		virtual_card = {"amount": card, "mode": virtual_card_payment_mode(pack_for(res.property))}
		notices.append({
			"code": "virtual_card",
			"message": _("The guest paid {0}. Charge {1}{2:,.2f} to the virtual card, not to the guest.")
			.format(res.get("channel") or "OTA", symbol, Amount(card, locale))})

	if any(r["kind"] == "virtual_card" for r in refunds):
		notices.append({
			"code": "virtual_card",
			"message": _("What was charged to the virtual card of {0} goes back to that card, not to the guest.")
			.format(res.get("channel") or "OTA")})

	needs_pin = bool(prop.get("require_cashier_pin"))
	till = _till(res.property)
	till_open = till["open"]
	money_due = bool(collect or refunds)
	if money_due and not till_open:
		blockers.append({
			"code": "till_closed", "step": "settle",
			"message": _("Your till is closed. Open it here to take or give back "
			             "money.") if till["can_open"] else
			_("Taking or giving back money needs an open till, and your role can't "
			  "open one. Ask {0} to settle the bill.").format(
				", ".join(_(r) for r in till["who_can_open"]))})
	can_check_out = _can_check_out()
	if in_house and not can_check_out:
		blockers.append({
			"code": "role_cannot_check_out", "step": "confirm",
			"message": _("Your role can settle the bill but not check the guest out. "
			             "Ask Front Desk or a Hotel Admin to press Check out.")})
	if credit and credit["blocked"]:
		blockers.append({
			"code": "credit_blocked", "step": "company",
			"message": _("Company credit is blocked: {0}").format(
				"; ".join(r for c in credit["checks"] if c["blocked"]
				          for r in c["reasons"])),
			"can_override": credit["can_override"]})
	open_bills = [b for b in pending if b["billable"]]
	if open_bills:
		blockers.append({
			"code": "pending_bills", "step": "review",
			"message": _open_bills_message(open_bills)})

	# a bill in credit because of the card, whose guest owes theirs: the two, not one less the other
	owed, refund_due = round(pos["owed"] + netted, 2), round(pos["refund_due"] + netted, 2)
	if declined > EPS:  # stays on the bill, to be claimed from the platform (HR-557b)
		owed = max(0.0, round(owed - declined, 2))
		refund_due = max(refund_due, round(sum(r["amount"] for r in refunds), 2))
		notices.append({
			"code": "virtual_card_declined",
			"message": _("{0}'s virtual card did not go through: {1} stays on the bill, to be claimed from {0}. "
			             "Nothing is charged to the guest for it.").format(
				res.get("channel") or "OTA", f"{symbol}{Amount(declined, locale):,.2f}")})
	for c in collect:
		# the group's bill the nights of this check-out open is undone with them: whoever takes this money is told whose bill
		# it is, and opens it (group_money.bill_to_pay). Its trial name was sent, and collecting said there is no such bill
		if c["folio_type"] == "Group" and not frappe.db.exists("Folio", c["folio"]):
			c["folio"] = res.group_booking
	# what the collect step takes: more than is owed when the virtual card is charged its whole
	# part after the guest paid theirs; what goes back to the guest then waits for it
	take = max(owed, round(sum(c["amount"] for c in collect), 2))
	if card_folio and not refunds:
		refund_due = 0.0
	if asks:
		refund_due = min(refund_due, round(sum(r["amount"] for r in refunds), 2))
	settled = take <= EPS and refund_due <= EPS
	hard = [b for b in blockers if b["code"] != "credit_blocked"]
	credit_stuck = bool(credit and credit["blocked"] and not credit["can_override"])
	city_total = round(sum(b for _f, _c, b in pos["to_city_ledger"]), 2)
	company_name = frappe.db.get_value(
		"Corporate Account", res.company, "company_name") if res.get("company") else None
	billing_rules = [
		{"charge_type": r.charge_type, "pay_by": r.pay_by}
		for r in frappe.get_all("Company Billing Rule",
		                        filters={"parent": res.company},
		                        fields=["charge_type", "pay_by"])
	] if res.get("company") else []
	room = frappe.db.get_value(
		"Room", res.room, ["name", "room_number", "housekeeping_status"],
		as_dict=True) if res.room else None
	for b in blockers:
		b.setdefault("amount", 0)
	if take > EPS:
		blockers.append({"code": "owed", "step": "settle", "amount": take,
		                 "message": _("Collect {0}{1:,.2f} before departure.")
		                 .format(symbol, Amount(take, locale))})
	if refund_due > EPS:
		blockers.append({"code": "refund", "step": "settle", "amount": refund_due,
		                 "message": _("Refund {0}{1:,.2f} before departure.")
		                 .format(symbol, Amount(refund_due, locale))})

	checkout_charges = round(sum(f["grand_total"] for f in own), 2)
	will_post = round(sum(
		flt(l["amount"]) + flt(l["gst_amount"]) for l in will_post_lines), 2)
	pending_not_on_folio = round(sum(
		flt(b["amount"]) for b in pending if b.get("billable")), 2)
	# Plain split for the desk: Folio View shows on_folio_now; this sheet
	# shows at_checkout (after remaining nights). Pending restaurant /
	# laundry is separate until posted or settled at the outlet.
	bill_split = {
		"on_folio_now": posted_charges,
		"at_checkout": checkout_charges,
		"will_post": will_post,
		"will_post_lines": [
			{"charge_type": l["charge_type"], "description": l["description"],
			 "posting_date": l["posting_date"], "amount": l["amount"],
			 "gst_amount": l["gst_amount"], "folio": l["folio"],
			 "folio_type": l["folio_type"], "group": l["group"]}
			for l in will_post_lines
		],
		"pending_not_on_folio": pending_not_on_folio,
		"guest_pays": owed,
		"company_pays": city_total,
		"company": res.company,
		"company_name": company_name,
		"rules": billing_rules,
		"explained": will_post > EPS or pending_not_on_folio > EPS
		             or bool(res.company) or city_total > EPS,
	}

	return {
		"reservation": {
			"name": res.name, "status": res.status, "guest": res.guest,
			"guest_name": res.guest_name, "company": res.company,
			"company_name": company_name,
			"group_booking": res.get("group_booking"),
			"room": res.room, "room_number": room.room_number if room else None,
			"room_type": res.room_type,
			"room_type_name": frappe.db.get_value(
				"Room Type", res.room_type, "room_type_name"),
			"check_in_date": str(res.check_in_date),
			"check_out_date": str(res.check_out_date),
			"adults": res.adults, "children": res.children,
			"vip": frappe.db.get_value("Guest", res.guest, "vip") if res.guest else 0,
		},
		"room": room,
		"currency_symbol": symbol,
		"money_locale": locale,
		"payment_modes": modes,
		"pin_required": needs_pin,
		"till_open": till_open,
		"till": till,
		"folios": folio_rows,
		"groups": groups,
		"bill_split": bill_split,
		"totals": {
			"charges": checkout_charges,
			"paid": round(sum(f["paid_total"] for f in own) + for_others, 2),
			"for_others": for_others,  # of what the guest owes, what is the rest of the group's, as its page says it (78C)
			"balance": round(sum(f["balance"] for f in own), 2),
			"owed": owed, "refund_due": refund_due,
			"city_ledger_eligible": city_total,
			"to_city_ledger": city_total,
		},
		"billing": {"company": res.company, "company_name": company_name,
		            "credit_allowed": bool(pos["to_city_ledger"]),
		            "rules": billing_rules},
		"city_ledger": [{"folio": f, "company": c, "amount": b,
		                 "company_name": frappe.db.get_value(
			                 "Corporate Account", c, "company_name") or c}
		                for f, c, b in pos["to_city_ledger"]],
		"credit": credit,
		"deposit": {
			"name": deposit.get("name"), "status": deposit.get("status"),
			"held": held, "folio": dep_folio,
			"collected_amount": flt(deposit.get("collected")),
			"withheld_amount": flt(deposit.get("withheld")),
			"refunded_amount": flt(deposit.get("refunded")),
			"balance": held,
		} if deposit.get("name") else None,
		"collect": collect,
		"refunds": refunds,
		"virtual_card": virtual_card,
		"pending_bills": pending,
		"late_checkout": late,
		"early_departure": early,
		"companions": companions,
		"blockers": blockers,
		"notices": notices,
		"settled": settled,
		"actions": {
			"can_checkout": in_house and settled and not hard and not credit_stuck,
			"can_check_out_role": can_check_out,
			"can_collect": bool(collect),
			"can_refund": bool(refunds),
			"can_city_ledger": bool(pos["to_city_ledger"]),
			"can_refund_deposit": held > EPS and bool(dep_folio),
			"can_withhold_deposit": held > EPS and in_house,
		},
	}


def _deposit_mode(folio: str, modes: list[str]) -> str | None:
	from kamra.deposit import _last_mode
	mode = _last_mode(folio)
	return mode if mode in modes else None


# --- leaving early -------------------------------------------------------------

EARLY_FEES = ("None", "One Night", "All Nights")


def early_departure_plan(res) -> dict | None:
	"""A guest in house checking out before the booked date: the nights they
	won't use and what the property's early-departure charge
	(settings: early_departure_fee) makes of them. None when the stay is
	not leaving early. Reads only.

	The stay is shortened to the business date (never below one night), so
	check-out posts only the nights stayed; the charge, if any, is the
	room rate of the first unused night or of all of them, one line per
	tax rate: each night is taxed as its room charge would have been (an
	Indian slab follows the night's tariff).

	The nights a platform collected (`platform`, up to `platform_until`) stay
	on the bill: the guest paid them there (the hotel gets that money, or a
	virtual card to charge), so the hotel has none of the guest's to give back.
	The platform refunds them, and its own change shortens the stay. Only the
	nights the hotel added after them can come off here."""
	if res.status != "Checked In" or res.get("is_day_use"):
		return None
	from frappe.utils import add_days, date_diff

	from kamra.business_date import get_business_date
	from kamra.folio import _nightly_gst, _nightly_room_rate, voucher_on_new_nights
	from kamra.settings import get_setting

	booked_out = getdate(res.check_out_date)
	# the calendar too: leaving in the morning before the night audit has
	# rolled the business date, last night was slept, not unused
	new_out = max(getdate(get_business_date(res.property)), getdate(nowdate()),
	              getdate(add_days(res.check_in_date, 1)))
	if new_out >= booked_out:
		return None
	from kamra.channel_payments import PAID_TO_PLATFORM, platform_nights_until
	platform_until = None
	if res.get("ota_collect") in PAID_TO_PLATFORM:
		platform_until = min(platform_nights_until(res), booked_out)
		if new_out < platform_until < booked_out:
			new_out = platform_until
	only_platform = bool(platform_until) and platform_until >= booked_out
	unused = [getdate(add_days(new_out, i))
	          for i in range(date_diff(booked_out, new_out))]
	# a % voucher is off these nights too; a fixed amount stays on the ones slept
	left = 1 - voucher_on_new_nights(res)
	rates = [round(flt(_nightly_room_rate(res, d)) * left, 2) for d in unused]
	taxes = [flt(_nightly_gst(res, d)) for d in unused]
	by_tax = {}
	for rate, tax in zip(rates, taxes):
		line = by_tax.setdefault(tax, {"nights": 0, "amount": 0.0, "tax_rate": tax})
		line["nights"] += 1
		line["amount"] = round(line["amount"] + rate, 2)
	policy = get_setting(res.property, "early_departure_fee")
	if policy not in EARLY_FEES or only_platform:
		policy = "All Nights"
	from kamra.credit import can_override
	return {
		"booked_check_out": str(booked_out),
		"new_check_out": str(new_out),
		"unused_nights": len(unused),
		"policy": policy,
		"fees": {"None": 0.0, "One Night": rates[0],
		         "All Nights": round(sum(rates), 2)},
		"lines": {"None": [],
		          "One Night": [{"nights": 1, "amount": rates[0], "tax_rate": taxes[0]}],
		          "All Nights": list(by_tax.values())},
		"can_override": can_override() and not only_platform,
		"platform": (res.get("channel") or "OTA") if platform_until else None,
		"platform_until": str(platform_until) if platform_until else None,
		"only_platform": only_platform,
	}


def apply_early_departure(reservation: str, reason: str,
                          fee: str | None = None) -> dict:
	"""Shorten a stay that is leaving early and post its early-departure
	charge. The stay goes through the amend path (api._amend_dates), so
	availability, the channel manager and the price all follow; the booked
	date and the reason stay on the reservation for the Early departures
	report. `fee` other than the property's policy is Finance's or a Hotel
	Admin's call (kamra.credit.can_override), never an agent's."""
	# locked: two clicks at once must not shorten and charge twice; the
	# second waits, then finds the stay already shortened and stops
	res = frappe.get_doc("Reservation", reservation, for_update=True)
	plan = early_departure_plan(res)
	if not plan:
		frappe.throw(_("This stay is not leaving before its booked date."))
	reason = (reason or "").strip()
	if not reason:
		frappe.throw(_("Give a reason for the early departure."))
	fee = fee or plan["policy"]
	if fee not in EARLY_FEES:
		frappe.throw(_("The early departure charge must be one of: {0}.").format(
			", ".join(EARLY_FEES)))
	if fee != plan["policy"] and plan["only_platform"]:
		frappe.throw(_("{0} collected this stay: the platform makes any refund, not the hotel.").format(
			plan["platform"]))
	if fee != plan["policy"] and not plan["can_override"]:
		frappe.throw(_("Only Finance or a Hotel Admin can change the early departure "
		               "charge from the property's policy ({0}).").format(_(plan["policy"])),
		             frappe.PermissionError)
	amount = plan["fees"][fee]
	from kamra.api import _amend_dates
	note = (f"early departure, {plan['unused_nights']} night(s) unused, "
	        f"charge {fee}" + (f" (policy {plan['policy']})" if fee != plan["policy"] else "")
	        + f": {reason}")
	# the guest has agreed to leave: the desk confirmed the shorter stay.
	# Role-gated by the caller; Finance has no Reservation DocPerm.
	res.flags.ignore_permissions = True
	booked, as_total = flt(res.amount_after_tax), not cint(res.get("auto_price"))
	_amend_dates(res, str(res.check_in_date), plan["new_check_out"],
	             confirm_price=1, note=note[:500], leaving=True)
	# the nights slept and the charge cost what was booked less what the nights
	# forgiven were booked for (folio._booked_rounding), when the nights not
	# slept held only the room the charge takes, and either the charge takes
	# them all or the total was given as one (typed, or a platform's): a stay
	# priced by the night costs its nights, as its invoice says
	from kamra.folio import EARLY_BOOKED
	gross = lambda rows: sum(flt(x["amount"]) * (1 + flt(x["tax_rate"]) / 100) for x in rows)  # noqa: E731
	unused, forgiven = gross(plan["lines"]["All Nights"]), gross(plan["lines"]["All Nights"]) - gross(plan["lines"][fee])
	anchor = (f"{EARLY_BOOKED}{booked:.2f}:{forgiven:.6f}"
	          if unused and abs(booked - flt(res.amount_after_tax) - unused) < 0.015
	          and (abs(forgiven) < 0.005 or as_total) else None)
	frappe.db.set_value("Reservation", res.name, {
		"booked_check_out_date": res.get("booked_check_out_date") or plan["booked_check_out"],
		"early_departure_reason": reason[:500]}, update_modified=False)
	if amount > EPS:
		from kamra.business_date import get_business_date
		from kamra.folio import _recalculate, target_folio
		from kamra.ledger import code_for_charge_type, save_folio
		# the charge stands in for room nights: it bills where the room does
		# (a company that pays the room pays it), as check-out would have
		# billed those nights
		folio = frappe.get_doc("Folio", target_folio(res, "Room"))
		# its own charge type, not Room: a Room line is a posted night
		# (deduped by date, counted in room nights and ADR); the rate rides
		# on the line, so each slab bills exactly
		for line in plan["lines"][fee]:
			folio.append("charges", {
				"posting_date": get_business_date(res.property),
				"charge_type": "Early Departure",
				"transaction_code": code_for_charge_type("Early Departure"),
				"reservation": res.name,
				"description": _("Early departure: {0} of {1} unused night(s) at {2}% tax", lang=kept_lang()).format(
					line["nights"], plan["unused_nights"], f"{line['tax_rate']:g}"),
				"qty": 1, "rate": line["amount"], "amount": line["amount"],
				"gst_rate": line["tax_rate"], "auto_posted": 1,
				"idempotency_key": anchor if line is plan["lines"][fee][0] else None,
			})
		_recalculate(folio)
		save_folio(folio)
	from kamra.channel_payments import follow_card
	follow_card(res.name)
	return {"ok": True, "reservation": res.name,
	        "check_out_date": plan["new_check_out"],
	        "booked_check_out": plan["booked_check_out"],
	        "unused_nights": plan["unused_nights"],
	        "fee": fee, "amount": amount}
