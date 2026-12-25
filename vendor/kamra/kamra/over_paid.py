# Copyright (c) 2026, HeyKoala and contributors
# For license information, please see license.txt

"""The desk's bell when the hotel is left with too much money on a booking the
platform collects (HR-496).

What the hotel took was right when it took it; then, before the guest arrives,
what is owed here goes down (an extra voided, the tax of a document taken off) or
a link is paid late. The platform's payment makes up for it on the bill, so no
screen asks for that money back. Only a person knows whether it is the guest's:
this tells the desk, and neither gives money back nor marks a debt.

And when the last room of a group still to leave is cancelled or does not come,
with the group's bill not settled (HR-501): no check-out will ask for it. Or when
that last room checks out and the fees of the rooms the group pays that did not
come are still to pay: its check-out does not settle them when the group's bill
does not pay it (Position.fees_with), and the bell of the room that did not come
kept quiet, this one still to leave (HR 68A)."""

from __future__ import annotations

import functools
import inspect

import frappe
from frappe.utils import flt


def bell_if_over(param: str, doctype: str = "Folio"):
	"""Decorator: rings once if what `param` (a name, or the document) has over when
	the function ends is more than before. Of two nested, only the outer one looks:
	a line voided and posted again is one change."""
	def wrap(fn):
		sig = inspect.signature(fn)

		@functools.wraps(fn)
		def inner(*args, **kwargs):
			name = _reservation_of(sig.bind(*args, **kwargs).arguments.get(param), doctype)
			watched = frappe.flags.kamra_over_watched or set()
			if not name or name in watched:
				return fn(*args, **kwargs)
			before = _quietly(_over, name)
			if before is None:  # not one a platform collects, or not still to come
				return fn(*args, **kwargs)
			frappe.flags.kamra_over_watched = watched | {name}
			try:
				out = fn(*args, **kwargs)
			finally:
				frappe.flags.kamra_over_watched = watched
			_quietly(_tell, name, before)
			return out
		return inner
	return wrap


def on_reservation_saved(doc, previous) -> None:
	"""The same for a booking saved with another total (its tax, its nights)."""
	if doc.name not in (frappe.flags.kamra_over_watched or ()):
		before = _quietly(_over, previous)
		if before is not None:
			_quietly(_tell, doc, before)


def _reservation_of(value, doctype: str) -> str | None:
	name = value if isinstance(value, str) or not value else value.name
	if not name or doctype == "Reservation":
		return name
	return frappe.db.get_value("Folio", {"name": name, "folio_type": "Guest"}, "reservation")


def _over(res) -> float | None:
	"""What the hotel has over on a booking a platform collects and still to
	come; None for any other."""
	from kamra.api import _DEPOSIT_STATUSES
	from kamra.channel_payments import PAID_TO_PLATFORM, over_paid_here
	if isinstance(res, str):
		row = frappe.db.get_value("Reservation", res, ["ota_collect", "status"], as_dict=True)
		if not row or row.ota_collect not in PAID_TO_PLATFORM or row.status not in _DEPOSIT_STATUSES:
			return None
		res = frappe.get_doc("Reservation", res)
	elif res.get("ota_collect") not in PAID_TO_PLATFORM or res.status not in _DEPOSIT_STATUSES:
		return None
	return over_paid_here(res)


def _tell(res, before: float) -> None:
	after = _over(res)
	if after is None or after - before <= 0.01:
		return
	from frappe import _

	from kamra.channel_manager import _tell_desk
	from kamra.localization import money_text
	doc = frappe.get_doc("Reservation", res) if isinstance(res, str) else res
	# in a group, what it had over before may be what it paid for the other rooms
	over = round(after - before, 2) if doc.get("group_booking") else after
	_tell_desk(doc, lambda: " ".join((
		_("{0} collects this booking and the hotel has taken {1} too much.").format(
			doc.get("channel") or _("The OTA"), money_text(doc.property, over)),
		_("If it is the guest's money, give it back from the bill before check-in."))), to_author=True)


def bell_if_group_left(res, before: str) -> str | None:
	"""Rings when this room, `before` still to come, was the last one of its group and
	the group's bill is not at 0. Call it once the money is in its place
	(group_money.settle). What it said, for the answer to whoever did it."""
	from kamra.group_money import LIVE
	if not res.get("group_booking") or before not in LIVE:
		return None
	return _quietly(_group_left, res)


def bell_if_fees_left(res) -> str | None:
	"""Rings when this room checked out the last of its group and the fees of the
	rooms the group pays that did not come are not paid. What it said."""
	if not res.get("group_booking"):
		return None
	return _quietly(_group_left, res, True)


def _group_left(res, fees_only: bool = False) -> str | None:
	from frappe import _

	from kamra.group_money import _NOT_THE_GUESTS, LIVE, Position
	from kamra.ledger import company_part_of
	from kamra.localization import money_text
	from kamra.notifications import in_desk_language, record
	group = res.group_booking
	if frappe.db.exists("Reservation", {"group_booking": group, "status": ("in", LIVE)}):
		return None  # that one settles the bill when it leaves
	bill = frappe.db.get_value("Folio", {"group_booking": group, "folio_type": "Group", "status": ("!=", "Closed")}, [
		"name", "folio_type", "group_booking", "reservation", "balance"], as_dict=True, order_by="creation desc")
	balance = round(flt(bill.balance), 2) if bill else 0.0
	company, part, back = None, 0.0, 0.0
	if balance > 0:
		company, part = company_part_of(bill)
	elif balance < 0:
		# what a platform or a company paid is not given back here
		back = min(-balance, sum(flt(x) for x in frappe.get_all("Folio Payment", filters={
			"parenttype": "Folio", "parent": bill.name, "mode": ("not in", _NOT_THE_GUESTS)}, pluck="amount")))
	# what is charged for a room that did not come is on its own bill, and the group pays it too
	position = Position(group)
	fees = position.unpaid_fees() if position.pays() else []
	if fees_only and not fees:
		return None  # its check-out settled the bill: what is left there is not for the bell
	collect = round(max(0.0, balance - part) + sum(f.balance for f in fees), 2)
	part, back = round(part, 2), round(back, 2)
	if max(collect, part, back) < 0.01:
		return None

	def say():
		out = [_("Nobody of this group is still to come or in house, and its bill is open.")]
		if collect >= 0.01:
			out.append(_("Left to collect: {0}.").format(money_text(res.property, collect)))
		if back >= 0.01:
			out.append(_("To give back: {0}.").format(money_text(res.property, back)))
		if part >= 0.01:
			out.append(_("{0} of it is on the credit of {1}.").format(money_text(res.property, part), company))
		return " ".join(out)

	text = in_desk_language(res.property, say)
	name = frappe.db.get_value("Group Booking", group, "group_name") or group
	opens = bill.name if balance else fees[0].name  # at 0, the fee is what is left to take
	record(res.property, "front-desk", f"{name[:60]}: {text}", doctype="Folio", name=opens,
	       route=f"/billing/{opens}", to_author=True)
	return text


def _quietly(fn, *args):
	"""A bell never stops a payment, a void or a booking from being saved."""
	try:
		return fn(*args)
	except frappe.QueryDeadlockError:
		raise  # the transaction is gone
	except Exception:
		from kamra.privacy import guest_traceback
		frappe.log_error(title="over-paid bell failed", message=guest_traceback())
		return None
