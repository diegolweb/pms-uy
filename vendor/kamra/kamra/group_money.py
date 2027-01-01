# Copyright (c) 2026, HeyKoala and contributors
# For license information, please see license.txt

"""Where the money of a group has to be, one rule for all of them.

A group's bill pays the nights of its rooms when the group has a company that
pays them or a main room, or because money was taken on that bill
(bill_pays_rooms, kamra.group_deposit). A room that pays its own charges, or
that a platform was paid for, is on its own. Of the rooms the bill pays:

- the nights are on the group's bill, the fee of a room that was cancelled, or
  did not come, on that room's folio, each guest's extras on theirs;
- what was paid on the bill, or by the main room, pays the nights first and then
  the fees; what another room paid for itself follows its nights, as far as the
  group still has to pay, and the rest is that guest's;
- what is left over is given back from the folio it was paid on, never a fee the
  hotel keeps. The last of these rooms to leave settles the bill.

`Position` reads it, `settle` puts the money in its place each time something
changes, and every screen reads what is over, or still to pay, from here. A move
is two lines of opposite sign, by the means it was paid: no till sees them."""

from __future__ import annotations

from copy import deepcopy

import frappe
from frappe.utils import flt

from kamra.folio import (
	_ROOM_CHARGES,
	ADVANCE_FROM,
	ADVANCE_TO,
	BILLED_OF_TOTAL,
	COMPANY_BILLING_DEFAULTS,
	NOT_VOIDED,
	_company_pays,
	beyond_total,
	_BILLS_OF_STAYS,
	_OF_STAYS,
	bill_doc,
	paid_by_group,
	stay_fees,
	to_come_by_bill,
)
from kamra.reads import once, once_of, stay_doc

ENDED = ("Cancelled", "No Show")
TO_COME = ("Confirmed", "Pending Payment", "Held")
LIVE = (*TO_COME, "Checked In")
CENT = 0.01
# a room's nights, each rounded, may miss the booking's total by this much
ROUNDING = 0.02
_NOT_THE_GUESTS = ("OTA Prepaid", "Company Credit")


class _Folio:
	"""One open folio and the lines of its payments that are the guest's: not a
	security deposit, nor what a platform or a company pays."""

	def __init__(self, row, lines):
		from kamra.deposit import REFUND_REASON
		self.name, self.balance, self.reservation = row.name, flt(row.balance), row.reservation
		self.came: dict = {}
		self.moved = 0.0  # what a move still to be written took from here, or brought
		deposits = {p.name for p in lines if p.payment_kind == "Security Deposit"}
		self.lines = [p for p in lines if p.name not in deposits and p.refund_of not in deposits
		              and not (p.reference or "").startswith(REFUND_REASON) and p.mode not in _NOT_THE_GUESTS]

	def by_mode(self, reference: str | None = None, kinds: tuple = ()) -> dict:
		"""{mode: what is here}, the newest first; only of these lines, if said."""
		out: dict = {}
		for p in reversed(self.lines):
			if (not reference or p.reference == reference) and (
					not kinds or p.payment_kind in kinds or flt(p.amount) < 0
					or (p.reference or "").startswith(ADVANCE_TO)):
				out[p.mode] = round(out.get(p.mode, 0.0) + flt(p.amount), 2)
		return out

	def came_from(self, origin: str) -> float:
		if origin not in self.came:
			self.came[origin] = round(sum(self.by_mode(f"{ADVANCE_FROM} {origin}").values()), 2)
		return max(0.0, self.came[origin])

	def credit(self, held: float = 0.0, kinds: tuple = ()) -> float:
		"""What the guest has here and could go elsewhere."""
		return max(0.0, round(min(-self.balance - held, sum(self.by_mode(kinds=kinds).values()) + self.moved), 2))

	def take(self, amount: float) -> None:
		"""`amount` comes in (below 0, goes out), only in this reading."""
		self.balance, self.moved = round(self.balance - amount, 2), round(self.moved + amount, 2)


def _rooms_of(groups) -> dict:
	"""{group: what `Position` reads of it that no bill still open says}: the group, its rooms, what was paid on a
	room's own bills already closed (`settled`) and the security deposits (`held`). Read at once for all of them."""
	groups = list(groups)
	out = {g: frappe._dict(rooms=[], settled={}, held={}) for g in groups}
	for g in frappe.get_all("Group Booking", filters={"name": ("in", groups)}, fields=["name", "master_reservation", "company"]):
		out[g.name].group = g
	for r in frappe.get_all(
			"Reservation", filters={"group_booking": ("in", groups)}, order_by="creation asc, name asc",
			fields=["name", "property", "status", "amount_after_tax", "pays_own_charges", "group_booking",
			        "company", "ota_collect", "channel", "ota_sent", "meal_plan", "over_capacity_charge", "pets",
			        "quote_snapshot", "source", "advance_due"]):
		out[r.group_booking].rooms.append(r)
	group_of_room = {r.name: g for g, x in out.items() for r in x.rooms}
	names = list(group_of_room) or [""]
	for f in frappe.get_all("Folio", filters={"reservation": ("in", names), "folio_type": "Guest", "status": "Closed"},
	                        fields=["reservation", {"SUM": "payments_total", "as": "paid"}], group_by="reservation"):
		out[group_of_room[f.reservation]].settled[f.reservation] = flt(f.paid)
	for d in frappe.get_all("Security Deposit", filters={"reservation": ("in", names), "balance": (">", 0)},
	                        fields=["reservation", "balance"]):
		out[group_of_room[d.reservation]].held[d.reservation] = flt(d.balance)
	return out


def _bills_of(groups) -> dict:
	"""{group: what `Position` reads of its bills}: the open ones of the group and its rooms (`folios`), their payments
	(`lines`), what each room has billed of its booking's total (`billed`) and what each bill has of each room's nights
	(`on`). Read at once for all of them."""
	groups = list(groups)
	rooms = {g: [r.name for r in once_of("rooms of", g, _rooms_of, of="rooms").rooms] for g in groups}
	names = [n for g in groups for n in rooms[g]] or [""]
	folios = frappe.get_all("Folio", or_filters={"reservation": ("in", names), "group_booking": ("in", groups)}, filters={
		"folio_type": ("in", ("Guest", "Group")), "status": ("!=", "Closed")},
		fields=["name", "reservation", "folio_type", "group_booking", "balance"], order_by="creation asc")
	lines: dict = {}
	for p in frappe.get_all("Folio Payment", filters={
			"parenttype": "Folio", "parent": ("in", [f.name for f in folios] or [""])}, order_by="idx asc",
			fields=["name", "parent", "payment_kind", "mode", "amount", "reference", "refund_of"]):
		lines.setdefault(p.parent, []).append(p)
	billed = dict(frappe.db.sql(
		"SELECT COALESCE(NULLIF(fc.reservation, ''), f.reservation) AS res, SUM(fc.total) FROM `tabFolio Charge` fc"
		" JOIN `tabFolio` f ON fc.parent = f.name " + _BILLS_OF_STAYS + " WHERE " + _OF_STAYS
		+ " AND (IFNULL(fc.reservation, '') != '' OR f.folio_type != 'Group')"
		" AND " + BILLED_OF_TOTAL + " GROUP BY res", {"names": names}))
	on: dict = {}
	bills = [f.name for f in folios if f.folio_type == "Group"]
	for bill, room, total in frappe.db.sql(
			"SELECT parent, reservation, SUM(total) FROM `tabFolio Charge` WHERE parent IN %s AND charge_type IN %s"
			" GROUP BY parent, reservation", (tuple(bills), tuple(_ROOM_CHARGES))) if bills else ():
		on.setdefault(bill, {})[room] = flt(total)
	out = {}
	for g in groups:
		mine = {*rooms[g]}
		out[g] = frappe._dict(folios=[f for f in folios if f.group_booking == g or f.reservation in mine],
		                      lines=lines, billed=billed, on=on)
	return out


def position_now(group: str) -> "Position":
	"""The group's Position, only to read, worked out once a list (kamra.reads)."""
	return once(("position", group), lambda: Position(group), of=("group", group))


def position_in_the_end(group: str) -> "Position":
	"""Position(group).in_the_end(), only to read, worked out once a list."""
	return once(("position in the end", group), lambda: Position(group).in_the_end(), of=("group", group))


class Position:
	"""The group's rooms, folios and money as they stand now."""

	def __init__(self, group: str):
		of, bills = once_of("rooms of", group, _rooms_of, of="rooms"), once_of("bills of", group, _bills_of, of="group")
		g = of.group
		self.group, self.main_name, self.company = group, g.master_reservation, g.company
		# a company pays its group's bill: there a guest's money is for it only when
		# it was paid ahead
		self.rooms = {r.name: frappe._dict(r) for r in of.rooms}  # its own: their amounts change below
		for r in self.rooms.values():
			if r.status in LIVE:  # what its bills will charge; a voided fee is taken off below (BILLED_OF_TOTAL)
				r.amount_after_tax = flt(r.amount_after_tax) + beyond_total(r, stands=False)
		self.by_company = bool(g.company and self.rooms and _company_pays(
			g.company, "Room", next(iter(self.rooms.values())).property))
		credit = bool(g.company and once(("credit", g.company), lambda: frappe.db.get_value(
			"Corporate Account", g.company, "credit_allowed")))
		# credit takes the whole bill only when the company pays the rooms, less the
		# extras the main room pays (main_extras); if not, the lines it does pay
		# (company_lines), and the rest is the group's to pay
		self.on_credit = credit and self.by_company
		self.kinds = ("Advance",) if self.by_company else ()
		# the rooms the group's bill pays, the main one too
		self.covered = {n: r for n, r in self.rooms.items() if paid_by_group(r)}
		# and those it pays only the meals or the extra guests of: their nights are someone else's
		self.partly = {n: r for n, r in self.rooms.items() if n not in self.covered and (
			(r.meal_plan and paid_by_group(r, "Meal Plan"))
			or (flt(r.over_capacity_charge) > 0 and paid_by_group(r, "Extra Guests")))}
		self.bill, self.own = None, {}
		for f in bills.folios:
			folio = _Folio(f, bills.lines.get(f.name, []))
			if f.folio_type == "Guest":
				self.own[f.reservation] = folio  # the newest one
			elif f.group_booking == group:
				self.bill = folio
		# what was paid on a room's own bills already closed: settled, it goes nowhere
		self.settled = of.settled
		self.company_part = company_lines(self.bill.name, g.company, next(iter(self.rooms.values())).property) \
			if credit and not self.by_company and (self.covered or g.master_reservation) and self.bill else 0.0
		if credit and not self.by_company and not self.covered and not g.master_reservation and self.bill:
			self.company_part = max(0.0, self.bill.balance)  # all of it (company_part)
		self.extras = main_extras(self.bill.name, group, g.company, next(iter(self.rooms.values())).property) \
			if self.on_credit and (self.covered or g.master_reservation) and self.bill else 0.0
		self.held = of.held
		self.main = self.rooms.get(self.main_name)
		for n in self._given_as_voucher():
			self.own.pop(n, None)
		self.payer = self.own.get(self.main_name)
		self.ahead: dict = {}  # what `in_the_end` counts on the bill and is still on each room's own folio
		self.outside: float | None = None  # what the money outside Kamra's bills pays first (`outside_first`), once read
		self.brought = 0.0  # what an app is still to write on the main room's folio, less what is given back (`main_gives_back`)
		# a line that names no booking (the cleaning fee, the pets) is of its folio's
		billed = bills.billed
		self.to_bill = {}
		for r in self.rooms.values():
			# not to the cent: the nights already there may end in part of one, and
			# with what is left they make the booking's total (folio._booked_rounding)
			left = round(flt(r.amount_after_tax) - flt(billed.get(r.name)), 6) if r.status in LIVE else 0.0
			self.to_bill[r.name] = left if abs(left) > ROUNDING else 0.0
		# of a room the group's bill pays, what is still to bill and is not that bill's (the meals,
		# the extra guests, the fees of a stay whose folio is not open yet): on its guest's own folio, whose money waits there for it (`waits`), or
		# on its own company's, the guest's to pay too when it has no credit (`theirs`)
		# What a company on credit takes by its rules of what comes is its part too (`company_part`).
		self.waits, self.theirs = {}, {}
		docs = {}  # read once, for `web_fees` below too
		for n, r in self.covered.items():
			fees = n not in self.own and (r.pets or flt(frappe.get_cached_value("Property", r.property, "cleaning_fee")) > 0)
			if self.to_bill[n] <= 0 or not (r.meal_plan or flt(r.over_capacity_charge) > 0 or fees):
				continue
			part = to_come_by_bill(docs.setdefault(n, stay_doc(n)))
			self.waits[n] = self.theirs[n] = max(0.0, part["Guest"])
			if part["Company"] > 0 and not frappe.db.get_value("Corporate Account", r.company, "credit_allowed"):
				self.theirs[n] += part["Company"]
			self.to_bill[n] = round(self.to_bill[n] - part["Guest"] - part["Company"], 6)
			if credit and not self.by_company:
				self.company_part = round(self.company_part + part["its company's"], 2)
		self.to_bill_partly = self.partly_due = 0.0  # `partly_due`: of those to come, what their own page asks for
		for n in self.partly:
			part = to_come_by_bill(stay_doc(n)) if self.rooms[n].status in LIVE else {"Group": 0.0}
			self.to_bill_partly += part["Group"]
			if credit and not self.by_company and part["Group"]:
				self.company_part = round(self.company_part + part["its company's"], 2)
			if self.rooms[n].status in TO_COME:
				self.partly_due += part["Group"] - (part["its company's"] if credit else 0.0)
		# a web booking of several rooms (public_api.book_rooms): the page asked the main room for
		# each room's fees too (its advance_due), which wait on that room's own folio. What
		# the main room has once the group's nights are paid pays them, up to that
		# (`web_fees`; `from_main`: what it pays of them before that folio opens, in_the_end)
		self.web_fees, self.from_main = {}, {}
		if self.main and self.main.source == "Website":
			for r in self._others():
				if r.source == "Website" and r.status in LIVE and (
						r.pets or flt(frappe.get_cached_value("Property", r.property, "cleaning_fee")) > 0):
					doc = docs.get(r.name) or stay_doc(r.name)
					fees = round(sum(a * (1 + t / 100) for a, t in stay_fees(doc)), 2)
					if (x := min(fees, flt(r.advance_due))) >= CENT:
						self.web_fees[r.name] = x
		self.on_bill = bills.on.get(self.bill.name, {}) if self.bill else {}
		self._over_on_card: dict = {}  # _card_back of each room, read once: it is a picture of one moment

	def _given_as_voucher(self) -> list:
		"""The rooms cancelled whose money was given as a credit note
		(api._do_cancel): there is none left on their folio."""
		return [r.name for r in self.rooms.values() if r.status == "Cancelled" and once(
			("given as voucher", r.name), lambda r=r: frappe.db.exists("Discount Voucher", {
				"property": r.property, "voucher_code": ("like", f"CN-{r.name.split('-')[-1]}-%")}))]

	def pays(self) -> bool:
		"""Is there money of some for others here? If not, each folio is on its own.
		Money on the bill of rooms that all pay their own is nobody's: it is over."""
		return bool(self.covered or self.main or (self.bill and self.bill.credit()))

	def needs(self) -> float:
		"""What the group's bill still needs to pay all its rooms, the nights to
		come too; below 0, what it has over. Not what a company on credit pays of it."""
		left = (self.bill.balance if self.bill else 0.0) + sum(self.to_bill[n] for n in self.covered) + self.to_bill_partly
		return round(left - min(self.company_part, max(0.0, left)), 2)

	def asks(self) -> float:
		"""What the guests still have to pay of `needs`: all of it, or only the extras
		the main room pays when a company on credit takes the rest."""
		left = max(0.0, self.needs())
		if not self.on_credit:
			return left
		return min(left, max(0.0, round(self.extras - self.bill.moved, 2))) if self.extras else 0.0

	def _others(self) -> list:
		return [r for r in self.covered.values() if r.name != self.main_name]

	def _for_itself(self, r, billed: bool = False) -> float:
		"""What a room paid for itself of what its nights cost on the group's bill
		(`billed`: of those already there)."""
		folio = self.own.get(r.name)
		if r.status not in LIVE or not folio:
			return 0.0
		nights = flt(self.on_bill.get(r.name)) + (0.0 if billed else self.to_bill[r.name])
		came = self.bill.came_from(r.name) if self.bill else 0.0
		return max(0.0, min(self._spare(r.name, self.kinds), round(nights - came, 2)))

	def _spare(self, name: str, kinds: tuple = ()) -> float:
		"""What a room's own folio has over what is its guest's there, the nights to come too."""
		return self.own[name].credit(self.held.get(name, 0.0) + self.waits.get(name, 0.0), kinds)

	def lacks(self) -> float:
		"""`needs`, once the rooms' own money pays theirs."""
		return round(self.needs() - sum(self._for_itself(r) for r in self._others()), 2)

	def fees(self) -> list:
		"""The folios of the rooms the group pays that will not come."""
		return [self.own[r.name] for r in self.covered.values() if r.status in ENDED and r.name in self.own]

	def payer_has(self) -> float:
		"""What the main room can pay for the others: not its own nights, when they
		are not the group's, nor what its platform's virtual card was charged beyond
		what the card pays for (the stay shortened): that goes back to the card
		(card_paid_over) and pays no other room. Moved to the fee of a room that did
		not come, check-out asked the guest for it to give it back to the card, and
		moved what they paid there too: it never let the main room leave."""
		if not self.payer:
			return 0.0
		has = self._spare(self.main_name, self.kinds) - self._card_back(self.main_name)
		nights = 0.0 if self.main_name in self.covered else self.to_bill[self.main_name]
		if nights and self.main.ota_collect == "OTA" and self.last(self.main_name):
			# the platform's own line on that folio pays them, not what its guest paid there for the group (a mate that left,
			# its money put right to less): taken off it, the link asked those 200 again and the page gave them back (110F)
			nights = max(0.0, round(nights - max(0.0, -self.payer.balance - self.payer.credit()), 2))
		return max(0.0, round(has - nights, 2))

	def _card_back(self, name: str) -> float:
		"""What of a room's money here is its virtual card's, beyond its part."""
		if self.rooms[name].ota_collect != "Virtual card":
			return 0.0
		if name not in self._over_on_card:
			from kamra.channel_payments import _guest_payments, card_paid_over
			res = stay_doc(name)
			self._over_on_card[name] = card_paid_over(res, _guest_payments(res))
		return self._over_on_card[name]

	def outside_first(self) -> bool:
		"""Does the main room's money still wait on its own folio for a group's bill that is not open, its own
		nights not being the group's (a platform collects them)? Then nothing puts it on that bill but the main
		room's check-out (`main_leaves`), and what the group's rooms paid outside Kamra's bills pays first (`_outside`)."""
		return bool(self.main and self.main_name not in self.covered and self.main.status in LIVE
		            and not (self.bill and self.bill.name))

	def _outside(self) -> float:
		"""What the group's rooms paid outside Kamra's bills pays of what the group lacks: each room's money there
		less what that room owes of its own, as channel_payments._outside_in_groups counts it; never what its
		platform's virtual card paid there. It goes to the group's bill (D-HR-165/175), so the main room's money pays
		only the rest and what it has beyond goes back to its guest (69A). Worked out once a reading."""
		if self.outside is None:
			from kamra.channel_payments import card_due
			from kamra.reservation_state import paid_outside_bills_of
			self.outside = 0.0
			for n, got in paid_outside_bills_of(list(self.rooms)).items():
				r, card = self.rooms[n], self.rooms[n].ota_collect == "Virtual card"
				if got.get("amount") is None or (card and got.get("card") is True):
					continue
				owes = 0.0
				if r.status in LIVE:
					owes = (self.own[n].balance if n in self.own else 0.0) + (
						self.theirs.get(n, 0.0) if n in self.covered else self.to_bill[n])
					if card:
						owes += self._card_back(n) - card_due(n)
				self.outside += max(0.0, round(flt(got["amount"]) - max(0.0, owes), 2))
		return self.outside

	def _settled_outside(self) -> float:
		"""What an app wrote on the main room's folio for its virtual card charged outside Kamra's bills, less what was
		given back since: the check-out writes it once its sheet is opened, and what the main room has then for the others is
		what it had before, not that (its page said so): the guest's own money it leaves over goes back to them (D-HR-170)."""
		if self.main.ota_collect != "Virtual card":
			return 0.0
		from kamra.channel_payments import VIRTUAL_CARD_KEY
		from kamra.reservation_state import paid_outside_bills_of
		got = paid_outside_bills_of([self.main_name]).get(self.main_name) or {}
		if got.get("card") is not True or not got.get("lines"):
			return max(0.0, self.brought)
		keys, left = (got["lines"], f"{VIRTUAL_CARD_KEY}{got['lines']}"), 0.0
		for p in frappe.get_all("Folio Payment", filters={"parenttype": "Folio", "parent": self.payer.name},
		                        order_by="idx asc", fields=["amount", "idempotency_key", "reference"]):
			if (p.idempotency_key or "").startswith(keys):
				left += flt(p.amount)
			elif flt(p.amount) < 0 and not (p.reference or "").startswith(ADVANCE_TO):
				left = max(0.0, left + flt(p.amount))
		return max(0.0, round(left + self.brought, 2))

	def next_move(self, ahead: bool = False, leaving: bool = False) -> tuple | None:
		"""(folio, the other folio, whose, amount, {mode: amount there is}, back?):
		the next thing to put in its place. `back`: from the other to the first.
		`ahead`: also what waits for a guest to arrive, as it will be in the end.
		`leaving`: the main room checks out (`main_leaves`): what it has for the others goes with it."""
		bill, payer, main = self.bill, self.payer, self.main
		for f in self.fees():  # a fee taken off: its money goes back where it was
			for source, whose in ((payer, self.main_name), (bill, bill and bill.name)):
				x = min(-f.balance, f.came_from(whose)) if source and source is not f else 0.0
				if x >= CENT:
					return source, f, whose, x, f.by_mode(f"{ADVANCE_FROM} {whose}"), True
		for n, f in self.own.items() if bill else ():
			# what a guest needs after all for what is theirs (a later extra) comes back: it
			# pays first what it would have, had the nights been billed after it
			if n in self.rooms and self.rooms[n].status == "Checked In" and (n in self.covered or n == self.main_name):
				x = min(round(f.balance + self.waits.get(n, 0.0), 2), bill.came_from(n))
				if x >= CENT:
					return f, bill, n, x, bill.by_mode(f"{ADVANCE_FROM} {n}"), True
		lacks = self.lacks()
		if bill and payer:
			x = min(-lacks, bill.came_from(self.main_name))
			if x >= CENT:
				return payer, bill, self.main_name, x, bill.by_mode(f"{ADVANCE_FROM} {self.main_name}"), True
		unpaid = [f for f in self.fees() if f.balance >= CENT]
		if bill and unpaid:
			x = min(-lacks, bill.credit(), unpaid[0].balance)
			if x >= CENT:
				return bill, unpaid[0], bill.name, x, bill.by_mode(), False
		for r in self._others():  # what each room paid for itself goes with its nights
			if r.status == "Checked In" or ahead:
				# as far as the group still has to pay: the fees nobody paid too
				x = min(self._for_itself(r, billed=not ahead),
				        round(self.needs() + sum(f.balance for f in self.unpaid_fees()), 2))
				if x >= CENT and (bill or ahead):
					return self.own[r.name], bill, r.name, x, self.own[r.name].by_mode(kinds=self.kinds), False
		if not payer:
			return None
		# before its guest arrives, the main room's money waits on its own folio
		if ahead or leaving or (main.status not in TO_COME and (bill or main.status in ENDED)):
			has = self.payer_has()
			if has >= CENT and lacks >= CENT and (leaving or self.outside_first()):
				lacks, has = max(0.0, round(lacks - self._outside(), 2)), round(has - self._settled_outside(), 2)
			x = min(lacks, has)
			if x >= CENT:
				return payer, bill, self.main_name, x, payer.by_mode(kinds=self.kinds), False
		unpaid = [f for f in unpaid if f is not payer]
		if unpaid:
			x = min(self.payer_has() - max(0.0, lacks), unpaid[0].balance)
			if x >= CENT:
				return payer, unpaid[0], self.main_name, x, payer.by_mode(kinds=self.kinds), False
		for n, fees in self.web_fees.items():  # the fees of a web booking's rooms, on their own folio
			f = self.own.get(n)
			if f and f is not payer and (self.rooms[n].status == "Checked In" or ahead):
				x = min(self.payer_has() - max(0.0, lacks), f.balance, round(fees - f.came_from(self.main_name), 2))
				if x >= CENT:
					return payer, f, self.main_name, x, payer.by_mode(kinds=self.kinds), False
		return None

	def in_the_end(self) -> "Position":
		"""This position with every guest arrived and the money in its place."""
		if not self.bill:  # opened with the first night
			self.bill = _Folio(frappe._dict(name="", balance=0.0, reservation=None), [])
		for _i in range(4 * len(self.rooms) + 4):
			move = self.next_move(ahead=True) if self.pays() else None
			if not move:
				break
			source, _target, whose, x, _modes, back = move
			self._make(move)
			if source is self.own.get(whose):
				self.ahead[whose] = round(self.ahead.get(whose, 0.0) + (-x if back else x), 2)
		# the fees of a web booking's room whose folio is not open yet: what waits for it there
		# is paid from the main room's, as the move above will be once it opens
		for n, fees in self.web_fees.items():
			if n not in self.own and self.payer and self.waits.get(n):
				x = min(self.waits[n], fees, round(self.payer_has() - max(0.0, self.lacks()), 2))
				if x >= CENT:
					self.payer.take(-x)
					self.waits[n], self.theirs[n] = round(self.waits[n] - x, 2), round(self.theirs[n] - x, 2)
					self.from_main[n] = x
		return self

	def _make(self, move: tuple) -> None:
		"""A move of `next_move`, only in this reading."""
		source, target, whose, x, _modes, back = move
		for f, amount in ((source, x if back else -x), (target, -x if back else x)):
			f.take(amount)
		target.came[whose] = round(target.came_from(whose) + (-x if back else x), 2)

	def _run(self, leaving: bool = False) -> None:
		"""What `settle`, or `main_leaves` (`leaving`), would write, only in this reading."""
		if leaving and not self.bill:  # `main_leaves` opens it
			self.bill = _Folio(frappe._dict(name="", balance=0.0, reservation=None), [])
		for _i in range(4 * len(self.rooms) + 4):
			if not (move := self.next_move(leaving=leaving)):
				break
			self._make(move)

	def over(self) -> list[tuple[str, str, float]]:
		"""[(booking, folio, what it has to give back)] once everything the group
		costs is paid, the nights to come too, each on the folio it was paid on: what
		the main room has over because another paid after it is told on the other.
		Read it from `in_the_end`. What the group's bill has over is told on the room
		whose check-out settles that bill (`told_on`), None while none does."""
		out = []
		if self.bill and self.bill.name:
			x = min(-self.needs(), self.bill.credit())
			if x > ROUNDING:
				out.append((self.told_on(), self.bill.name, x))
		mine = {}
		for n, f in self.own.items():
			if n in self.covered or n == self.main_name:
				x = self._spare(n)
				if n not in self.covered:
					x -= self.to_bill[n]
				mine[n] = max(0.0, x)
		for n, x in self._paid_after(mine.get(self.main_name, 0.0)).items():
			mine[self.main_name] -= x
			mine[n] = mine.get(n, 0.0) + x
		out += [(n, self.own[n].name, round(x, 2)) for n, x in mine.items() if x > ROUNDING]
		return out

	def told_on(self) -> str | None:
		"""The room whose page, «Hoy» and «Por cobrar» tell what the group's bill has over (`over`): the one whose
		check-out settles that bill (`last`, `settles`; D-HR-165), which gives it back. While another room of the group
		is to come or in and none of those still to leave settles it, none: a check-out before gives none of it back,
		so no page says to (68N-9: the main room said 100 to give back that its check-out left on the bill, and the
		other room's said nothing of the 100 its check-out gave back). With every room gone, the main room's."""
		live = [n for n, r in self.rooms.items() if r.status in LIVE]
		if not live:
			return self.main_name or self.bill.reservation
		lasts = [n for n in live if self.last(n)]
		return self.main_name if self.main_name in lasts else next(iter(lasts), None)

	def _paid_after(self, over: float) -> dict:
		"""{another room: its part of what the main room, still to come, has `over`}: the
		last money in is what is over, and while nobody arrives each payment waits on
		the folio it was made on, so it can be given back there (no more than there is)."""
		rooms = {n: x for n, x in self.ahead.items() if n != self.main_name and x > ROUNDING}
		if over <= ROUNDING or not rooms or self.main.status not in TO_COME:
			return {}
		rooms[self.main_name] = over
		lines = [(n, p) for n in rooms for p in self.own[n].lines]
		back: dict = {}
		for _n, p in lines:
			if p.refund_of:
				back[p.refund_of] = back.get(p.refund_of, 0.0) - flt(p.amount)
		lines = [(n, p) for n, p in lines if flt(p.amount) > 0 and not (p.reference or "").startswith((ADVANCE_FROM, ADVANCE_TO))]
		# a payment's own line has the hour of its folio: the ledger has the payment's
		at = dict(frappe.get_all("Folio Ledger Entry", filters={
			"source_doctype": "Folio Payment", "source_name": ("in", [p.name for _n, p in lines] or [""])},
			fields=["source_name", {"MIN": "creation", "as": "at"}], group_by="source_name", as_list=True))
		out: dict = {}
		for n, p in sorted((x for x in lines if x[1].name in at), key=lambda x: at[x[1].name], reverse=True):
			x = round(min(over, rooms[n], flt(p.amount) - back.get(p.name, 0.0)), 2)
			if x > 0:
				over, rooms[n], out[n] = round(over - x, 2), round(rooms[n] - x, 2), round(out.get(n, 0.0) + x, 2)
		out.pop(self.main_name, None)
		return out

	def due(self) -> dict:
		"""{room to come the group pays: what is still to pay for it}: its extras
		and its part of what the group lacks; with a main room that still comes or
		is in, all of it is the main room's and the others' is 0, unless its own nights
		are not on the bill: a platform collects them, and it takes nothing of the
		others' (channel_payments.left_to_take_here). Read it from `in_the_end`."""
		return {n: round(part + max(0.0, (self.own[n].balance if n in self.own else 0.0) + self.theirs.get(n, 0.0)), 2)
		        for n, part in self._parts().items()}

	def _parts(self) -> dict:
		"""{room to come the group pays: its part of what the group lacks} (`due`)."""
		main = self.main_name if self.main_name in self.covered and self.main.status in LIVE else None
		# the main room's extras are no part of the others' nights
		lacks = 0.0 if self.on_credit and not main else max(0.0, round(self.asks() - self.partly_due, 2))
		out = {}
		for n, r in reversed(self.covered.items()):
			if r.status in TO_COME:
				paid = self.bill.came_from(n) if n != self.main_name else 0.0
				part = lacks if n == main else 0.0 if main else min(
					lacks, max(0.0, self.to_bill[n] + flt(self.on_bill.get(n)) - paid))
				lacks = round(lacks - part, 2)
				out[n] = part
		return out

	def with_the_last(self) -> float:
		"""What the group lacks that no room's own figures say (`due`, `settles`): with
		more than one room still to leave, what is not asked of those to come is
		asked when the last one leaves. Read it from `in_the_end`."""
		live = [r for r in (*self.covered.values(), *self.partly.values()) if r.status in LIVE]
		if not live or (len(live) == 1 and live[0].status == "Checked In"):
			return 0.0
		return max(0.0, round(self.unpaid() - self.partly_due - sum(self._parts().values()), 2))

	def unpaid(self) -> float:
		"""What the group still has to pay, the fees nobody paid too; not what a company
		takes on credit. Read it from `in_the_end`."""
		if self.on_credit:
			return self.asks()
		return max(0.0, round(self.needs() + sum(f.balance for f in self.unpaid_fees()), 2))

	def paid_split(self) -> dict:
		"""{room to come the group pays: the money that came in for it}, the other
		face of `due`: what it paid itself, on its folio or moved to the group's bill,
		and its part of the rest of what the group has for these rooms' nights. That
		rest pays the rooms that are not the main one first, oldest first, and then
		the main room, as `due` asks the main room for all that lacks. What the main
		room or a company pays and has not come in yet is no room's money; a
		company's credit is never money. Read it from `in_the_end`."""
		out = {}
		for n, paid in self._nights_paid().items():
			own = self.own.get(n)
			here = max(0.0, round(sum(own.by_mode().values()) + own.moved, 2)) if own else 0.0
			out[n] = round(paid + here + max(0.0, self.settled.get(n, 0.0)) + self.from_main.get(n, 0.0), 2)
		return out

	def _nights_paid(self) -> dict:
		"""{room to come the group pays: the money the group's bill has for its nights} (`paid_split`)."""
		rooms = [r for r in self.covered.values() if r.status in TO_COME]
		nights = {r.name: max(0.0, round(self.to_bill[r.name] + flt(self.on_bill.get(r.name)), 2)) for r in rooms}
		came = {n: min(nights[n], self.bill.came_from(n)) if self.bill else 0.0 for n in nights}
		rest = max(0.0, round(sum(nights.values()) - max(0.0, self.needs() - self.partly_due) - sum(came.values()), 2))
		out = {}
		for r in sorted(rooms, key=lambda r: r.name == self.main_name):  # stable: in the order they were made
			part = min(rest, max(0.0, round(nights[r.name] - came[r.name], 2)))
			rest = round(rest - part, 2)
			out[r.name] = came[r.name] + part
		return out

	def credit_split(self) -> dict:
		"""{room in house or gone the group's bill pays: what of its nights the group's
		company takes on credit}, what `covered` says of those to come
		(api._stay_balances): what those leave of all the company takes, the last made
		first, for the money that came in pays the first ones (`paid_split`). Read it
		from `in_the_end`."""
		if not self.on_credit:
			return {}
		# what is already on the company's account, and the nights of the bills settled with it
		bills = frappe.get_all("Folio", filters={"group_booking": self.group, "folio_type": "Group"}, fields=["name", "status"])
		taken = sum(flt(x) for x in frappe.get_all("Folio Payment", filters={
			"parenttype": "Folio", "parent": ("in", [b.name for b in bills] or [""]), "mode": "Company Credit"}, pluck="amount"))
		settled = {n: flt(t) for n, t in frappe.db.sql(
			"SELECT reservation, SUM(total) FROM `tabFolio Charge` WHERE parent IN %s AND charge_type IN %s GROUP BY reservation",
			(tuple(b.name for b in bills if b.status == "Closed") or ("",), tuple(_ROOM_CHARGES)))}
		nights = {n: max(0.0, round(flt(self.on_bill.get(n)) + settled.get(n, 0.0) + self.to_bill[n], 2)) for n in self.covered}
		left = taken + max(0.0, self.needs()) - self.asks()
		own, parts = self._nights_paid(), self._parts()
		left -= sum(max(0.0, nights[n] - paid - parts.get(n, 0.0)) for n, paid in own.items())
		out = {}
		for n, r in reversed(self.covered.items()):
			if r.status in ("Checked In", "Checked Out"):
				out[n] = max(0.0, round(min(left, nights[n]), 2))
				left -= out[n]
		return out

	def unpaid_fees(self) -> list:
		"""The fees of the rooms that will not come that the group's money did not pay."""
		return [f for f in self.fees() if f.balance >= CENT]

	def last(self, name: str) -> bool:
		"""Is the group's bill settled when this room leaves? Yes for the last of those
		with nights, meals or extra guests on it, now or to come. With none of them, for the
		main room; after it, for the last with an extra there, or the last of the group."""
		others = [n for n, r in self.rooms.items() if n != name and r.status in LIVE]
		if any(n in self.covered or n in self.partly for n in others):
			return False
		if name in self.covered or name in self.partly or name == self.main_name or not others:
			return True
		if self.main_name in others:
			return False
		extras = set(frappe.get_all("Folio Charge", filters={
			"parenttype": "Folio", "parent": self.bill.name}, pluck="reservation")) \
			if self.bill and self.bill.name and abs(self.bill.balance) >= CENT else set()
		return name in extras and not extras.intersection(others)

	def fees_with(self, name: str) -> list:
		"""`unpaid_fees`, when this room settles them: never one that has nothing to do
		with what the group's bill pays."""
		return self.unpaid_fees() if name in self.covered or name in self.partly else []

	def settles(self, name: str) -> float:
		"""What is settled of the group's bill, and of the fees nobody paid, when this
		room leaves: all of it with the last one, less what a company takes on credit."""
		if not self.last(name):
			return 0.0
		left = round(self.needs() + sum(f.balance for f in self.fees_with(name)), 2)
		if left > CENT and self.on_credit:
			left = self.asks()
		return left if abs(left) > CENT else 0.0


def _lines(bill: str | None) -> list:
	"""[(kind of charge, what a bill has of it)]."""
	return [(kind, flt(total)) for kind, total in frappe.db.sql(
		"SELECT fc.charge_type, SUM(fc.total) FROM `tabFolio Charge` fc WHERE fc.parenttype = 'Folio'"
		" AND fc.parent = %s AND " + NOT_VOIDED + " GROUP BY fc.charge_type", (bill,))]


def _paid_on(bill: str | None) -> tuple[float, float]:
	"""(what its company already took on credit of a bill, less what came back; what
	the guests paid on it)."""
	credit, guests = frappe.db.sql(
		"SELECT SUM(IF(mode = 'Company Credit', amount, 0)), SUM(IF(mode = 'Company Credit', 0, amount))"
		" FROM `tabFolio Payment` WHERE parenttype = 'Folio' AND parent = %s", (bill,))[0]
	return flt(credit), flt(guests)


def company_lines(bill: str | None, company: str, property: str) -> float:
	"""What of a group's bill is of the kinds of charge its company pays by its rules
	and is not on its credit yet."""
	return max(0.0, round(sum(total for kind, total in _lines(bill) if _company_pays(company, kind, property))
	                      - _paid_on(bill)[0], 2))


def main_extras(bill: str | None, group: str, company: str, property: str) -> float:
	"""What the guests have still to pay of the bill of a group whose company pays the
	rooms on credit: the extras its main room pays for all (master_pays) and the
	company's rules leave out. The stay as sold is the company's."""
	g = frappe.db.get_value("Group Booking", group, ["master_reservation", "master_pays"], as_dict=True)
	covered = COMPANY_BILLING_DEFAULTS.get(g.master_pays, frozenset()) if g.master_reservation else frozenset()
	extras = sum(total for kind, total in _lines(bill) if kind not in _ROOM_CHARGES
	             and (covered is None or kind in covered) and not _company_pays(company, kind, property))
	# each in cents: half a cent of a tax is nobody's to pay
	return max(0.0, round(round(extras, 2) - round(_paid_on(bill)[1], 2), 2)) if extras > 0 else 0.0


def company_part(bill, company: str) -> float | None:
	"""What a company on credit takes of its group's bill; None, all of it: it pays
	the rooms and the main room no extras there, or no room is on the bill of a group
	with no main room. When the
	rooms are there because the main room, or the bill itself, pays them, only the
	lines its rules say."""
	rooms = frappe.get_all("Reservation", filters={"group_booking": bill.get("group_booking")}, fields=[
		"name", "property", "pays_own_charges", "group_booking", "company", "ota_collect", "channel", "ota_sent"])
	if not rooms or not (any(paid_by_group(r) for r in rooms) or frappe.db.get_value(
			"Group Booking", bill.get("group_booking"), "master_reservation")):
		return None
	if _company_pays(company, "Room", rooms[0].property):
		extras = main_extras(bill.get("name"), bill.get("group_booking"), company, rooms[0].property)
		return round(round(flt(bill.get("balance")), 2) - extras, 2) if extras else None
	return company_lines(bill.get("name"), company, rooms[0].property)


def in_the_end(group: str | None) -> Position | None:
	"""What the group will have over or owe. None: each room is on its own."""
	if not group:
		return None
	return position_in_the_end(group) if position_now(group).pays() else None


def settle(group: str | None) -> bool:
	"""Put the group's money where it belongs: was anything moved? Nothing to do a
	second time."""
	if not group:
		return False
	position = Position(group)
	if not position.pays():
		return False
	_rehang(position)
	if not position.next_move():
		return False
	_lock(position)
	moved = False
	for _i in range(4 * len(position.rooms) + 4):
		move = position.next_move()
		if not move:
			break
		_move(group, *move)
		moved, position = True, Position(group)
	return moved


def main_leaves(res) -> bool:
	"""The main room of a group checks out and its own nights are not the group's (a platform collects them), with
	rooms the group pays still to come: nothing opened the group's bill, and what the main room has for them, which
	their pages count as paid (`in_the_end`), was still on its own folio. Its check-out gave it back and then asked the
	others for it (69A): it goes to the group's bill first, opened for it. What is left on its folio is its guest's. Was
	anything moved?"""
	group = res.get("group_booking")
	if not group or frappe.db.get_value("Group Booking", group, "master_reservation") != res.name:
		return False
	position = Position(group)
	if not position.payer or not position.pays() or not position.outside_first():
		return False
	_lock(position)
	position, moved, outside = Position(group), False, None
	for _i in range(4 * len(position.rooms) + 4):
		position.outside = outside  # as it was before the first move
		move = position.next_move(leaving=True)
		if not move:
			break
		outside = position.outside
		_move(group, *move)
		moved, position = True, Position(group)
	return moved


def main_gives_back(group: str, brings: float) -> float:
	"""What the check-out of the group's main room, its own nights a platform's, gives back to its guest off its folio
	once an app writes there `brings`, its virtual card charged outside Kamra's bills. Worked out as the check-out does:
	`settle`, then `main_leaves` each time its sheet is read, and what is over is given back, until nothing is."""
	position = Position(group)
	if not position.payer or not position.pays():
		return 0.0
	main, payer = position.main_name, position.payer
	position.main.status = "Checked In"
	if not position.bill and any(r.status == "Checked In" for r in position._others()):
		position.bill = _Folio(frappe._dict(name="to come", balance=0.0, reservation=None), [])  # their first night opens it
	payer.take(brings)
	position.brought, given = brings, 0.0
	for _i in range(len(position.rooms) + 4):
		position._run()
		sheet = position
		if position.outside_first():
			sheet = deepcopy(position)  # the sheet is read and undone: the check-out writes it
			sheet._run(leaving=True)
		over = round(-sheet.payer.balance - sheet.held.get(main, 0.0) - sheet._card_back(main)
		             - (0.0 if main in sheet.covered else sheet.to_bill[main]), 2)
		if over < CENT:
			break
		payer.take(-over)
		position.brought, given = position.brought - over, round(given + over, 2)
	return given


def _lock(position: Position) -> None:
	# a booking is always locked before its folio
	frappe.db.get_value("Reservation", position.main_name or (position.bill and position.bill.reservation)
	                    or next(iter(position.rooms)), "name", for_update=True)
	for name in sorted(f.name for f in (position.bill, *position.own.values()) if f):
		frappe.db.get_value("Folio", name, "name", for_update=True)


def pay_group_part(stay: str, folio: str, amount: float, mode: str) -> float:
	"""The last room of a group paid `amount` through a link on its own folio: the link
	asked for what the group still owes too, less what this room had over
	(api.stay_account), and that goes to the group's bill, so check-out asks nothing and
	gives nothing back. Never what its own bill needs, nor a security deposit. What was
	moved."""
	group = frappe.db.get_value("Reservation", stay, "group_booking")
	if not group:
		return 0.0
	from kamra.api import _stay_balance
	money = _stay_balance(stay, deposit_apart=True)
	part = flt(money.get("group_part"))
	x = round(min(part, part - flt(money["due"])), 2)
	if money.get("unknown") or x < CENT:
		return 0.0
	position = Position(group)
	own = position.own.get(stay)
	if not own or own.name != folio:
		return 0.0
	_lock(position)
	# with what its own nights still to come will take: what is there of a room pays them first
	x = round(x + max(0.0, Position(group).in_the_end().ahead.get(stay, 0.0)), 2)
	_move(group, own, position.bill, stay, x, {mode: flt(amount), **own.by_mode()}, False)
	settle(group)  # and from there, the fees nobody paid
	return x


def bill_to_pay(folio: str) -> str:
	"""The bill a payment goes on: `folio`; or, given the name of a group (checkout.checkout_context, when its bill is not
	open yet: its last room leaves the day it came, before its first night is posted), that group's bill, opened for it as
	the check-out opens it (`_move`). Only with a room in house whose check-out settles it: any other time the name is
	left as it is, and there is no such bill."""
	if not folio or not frappe.db.exists("Group Booking", folio):
		return folio
	position = Position(folio)
	if not any(r.status == "Checked In" and position.last(n) for n, r in position.rooms.items()):
		return folio
	from kamra.crs import assert_property_access
	from kamra.folio import open_group_folio
	assert_property_access(next(iter(position.rooms.values())).property)
	_lock(position)
	return open_group_folio(folio)


def _rehang(position: Position) -> None:
	"""The bill of a group hangs from a room: when that one will not come, from
	another that does, so its money pays the stay and somebody is asked for it."""
	bill = position.bill
	anchor = bill and position.rooms.get(bill.reservation)
	if not anchor or anchor.status not in ENDED:
		return
	live = sorted((r for r in position.covered.values() if r.status in (*LIVE, "Checked Out")),
	              key=lambda r: ("Checked In", *TO_COME, "Checked Out").index(r.status))
	if not live:
		return
	bill.reservation = live[0].name
	frappe.db.set_value("Folio", bill.name, {
		"reservation": bill.reservation, "guest": frappe.db.get_value("Reservation", bill.reservation, "guest")})
	if live[0].status not in TO_COME:
		from kamra.ledger import transfer_advances_to_guest
		transfer_advances_to_guest(bill.reservation)


def group_of(folio: str) -> str | None:
	"""The group of a folio's booking, or the one whose bill it is."""
	row = frappe.db.get_value("Folio", folio, ["group_booking", "reservation"], as_dict=True)
	return row and (row.group_booking or (row.reservation and frappe.db.get_value(
		"Reservation", row.reservation, "group_booking")))


def settle_folio(folio: str) -> bool:
	"""`settle` for the group of a folio; and of a stay in house, what its advances pay
	of its company's bill (folio.pay_nights_from_advances)."""
	moved = settle(group_of(folio))
	stay = frappe.db.get_value("Folio", folio, "reservation")
	if stay and frappe.db.get_value("Reservation", stay, "status") == "Checked In" \
			and frappe.db.exists("Folio", {"reservation": stay, "folio_type": "Company", "status": "Open"}):
		from kamra.folio import pay_nights_from_advances
		pay_nights_from_advances(frappe.get_doc("Reservation", stay))
	return moved


def on_reservation_update(doc, method=None) -> None:
	"""A room of the group ended, or costs something else."""
	before = doc.get_doc_before_save()
	if doc.get("group_booking") and (not before or (before.status, before.group_booking) != (doc.status, doc.group_booking)):
		from kamra.payments import watch_group_links
		watch_group_links(doc.group_booking)
	if not doc.get("group_booking") or not before:
		return
	if (doc.status != before.status and doc.status in (*ENDED, "Checked Out")) \
			or abs(flt(doc.amount_after_tax) - flt(before.amount_after_tax)) >= CENT:
		settle(doc.group_booking)
	if doc.status in ENDED:
		from kamra.over_paid import bell_if_group_left
		doc.flags.group_bill_left = bell_if_group_left(doc, before.status)
	elif doc.status == "Checked Out" and before.status == "Checked In":
		# the last one out, the group's bill not paying it: the fee of one that did not come is left
		from kamra.over_paid import bell_if_fees_left
		doc.flags.group_bill_left = bell_if_fees_left(doc)


def fees_left(res, fields: list) -> list:
	"""The folios of the fees of a group's rooms that will not come that are still
	to pay: the last room to leave settles them with the group's bill."""
	position = Position(res.group_booking)
	names = [f.name for f in position.fees_with(res.name)] if position.pays() else []
	return frappe.get_all("Folio", filters={"name": ("in", names)}, fields=fields,
	                      order_by="creation asc") if names else []


def fees_alone(group: str | None) -> list:
	"""[(room, its folio, what is owed)] of a group whose rooms each pay their own (no `in_the_end`): the fees nobody paid
	yet of its rooms cancelled or that did not come, while another is to come or in. They are part of what the group costs:
	what its rooms left over outside Kamra's bills covers them before any of it goes back. Worked out each time, so it follows
	that money up and down; the app writes it when the last room leaves (76B). With a main room, `unpaid_fees` says them.
	None in a group with a room its platform's virtual card pays: as it was."""
	rows = frappe.db.sql(
		"""SELECT r.name, r.status, r.ota_collect, f.name AS folio, f.balance FROM `tabReservation` r
		   LEFT JOIN `tabFolio` f ON f.reservation = r.name AND f.folio_type = 'Guest'
		   WHERE r.group_booking = %s ORDER BY r.creation, r.name, f.creation""", (group,), as_dict=True) if group else []
	back = {r.name for r in rows if flt(r.balance) < -CENT}  # money to give back on its own bill: nothing is asked of it
	fees = [(r.name, r.folio, round(flt(r.balance), 2)) for r in rows
	        if r.status in ENDED and r.name not in back and flt(r.balance) >= CENT]
	if not fees or not any(r.status in LIVE for r in rows) or any(r.ota_collect == "Virtual card" for r in rows) \
			or in_the_end(group):
		return []
	return fees


def settled_with(res) -> bool:
	"""Is the group's bill settled when this room leaves? (`Position.last`)"""
	return bool(res.get("group_booking")) and Position(res.group_booking).last(res.name)


def bill_with_money_of(folio, refund: str) -> str | None:
	"""The group's open bill that has what was paid on a room's folio, closed
	since: a refund of that payment counts there. Once it is there, that bill is
	still the one, whatever is left on it."""
	group = folio.reservation and frappe.db.get_value("Reservation", folio.reservation, "group_booking")
	if not group or folio.folio_type != "Guest":
		return None
	bill = Position(group).bill
	return bill.name if bill and (bill.came_from(folio.reservation) >= CENT or any(
		p.reference == refund for p in bill.lines)) else None


def _move(group: str, source, target, whose: str, amount: float, modes: dict, back: bool) -> None:
	"""Two lines for each means of payment: out of `source` into `target`, or the
	same lines the other way round (`back`). No target: the group's bill, opened."""
	from kamra.folio import _business_date, _recalculate, open_group_folio
	from kamra.ledger import save_sums
	src = bill_doc(source.name)
	dst = bill_doc(target.name if target else open_group_folio(group))
	left, rows, sign = round(amount, 2), [], -1 if back else 1
	status = frappe.db.get_value("Reservation", dst.reservation, "status")
	for mode, has in modes.items():
		part = round(min(left, has), 2)
		if part < CENT:
			continue
		left = round(left - part, 2)
		for doc, value, reference in ((src, -sign * part, f"{ADVANCE_TO} {dst.name}"),
		                              (dst, sign * part, f"{ADVANCE_FROM} {whose}")):
			# on the bill of a group nobody has arrived of, it is still an advance
			kind = "Advance" if doc is dst and not back and dst.folio_type == "Group" and status in TO_COME else "Payment"
			rows.append((doc, doc.append("payments", {
				"posting_date": _business_date(doc.property), "payment_kind": kind, "mode": mode, "amount": value,
				"reference": reference, "currency": frappe.get_cached_value("Property", doc.property, "currency")})))
	for doc in (src, dst):
		_recalculate(doc)
	saved = [save_sums(doc) or doc.save(ignore_permissions=True) for doc in (src, dst)]
	for doc, row in rows if saved != [True, True] else ():  # a trial of which only the sums are read keeps no ledger
		_to_ledger(doc, row)
	owner = src.reservation if src.folio_type == "Guest" else None
	if owner and frappe.db.get_value("Reservation", owner, "status") in (*TO_COME, *ENDED):
		paid = flt(frappe.db.get_value("Reservation", owner, "advance_paid"))
		frappe.db.set_value("Reservation", owner, "advance_paid",
		                    max(0.0, round(paid - sign * (amount - left), 2)), update_modified=False)


def _to_ledger(doc, row) -> None:
	"""A moved line in the ledgers: what leaves an advance still held for an
	arrival leaves the Deposit ledger, and goes back to it; the rest is the
	Guest ledger's."""
	from kamra.ledger import PAYMENT_CODES, _advance_held, record_payment_ledger, write_ledger_entry
	if row.payment_kind == "Advance":
		return record_payment_ledger(doc, row.as_dict())
	left = round(flt(row.amount), 2)
	for p in doc.payments:
		if p.payment_kind != "Advance" or flt(p.amount) <= 0 or p.name == row.name or abs(left) < CENT:
			continue
		held = _advance_held(doc.name, p.name)
		if left < 0:
			part = -min(-left, held)
		else:
			applied = flt(frappe.db.sql(
				"""SELECT SUM(credit - debit) FROM `tabFolio Ledger Entry` WHERE ledger = 'Guest'
				   AND source_doctype = 'Folio Payment' AND source_name = %s AND folio = %s""", (p.name, doc.name))[0][0])
			part = min(left, round(flt(p.amount) - held - applied, 2))
		part = round(part, 2)
		if part * left <= 0:
			continue
		write_ledger_entry(
			property=doc.property, folio=doc.name, ledger="Deposit", debit=max(0.0, -part), credit=max(0.0, part),
			description=f"Payment {row.mode}", transaction_code=PAYMENT_CODES["Advance"][0],
			source_doctype="Folio Payment", source_name=p.name)
		left = round(left - part, 2)
	if abs(left) >= CENT:
		record_payment_ledger(doc, {**row.as_dict(), "amount": left}, ledger="Guest")
