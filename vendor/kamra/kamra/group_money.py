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

import frappe
from frappe.utils import flt

from kamra.folio import _ROOM_CHARGES, ADVANCE_FROM, ADVANCE_TO, IN_BOOKING_TOTAL, NOT_VOIDED, paid_by_group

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


class Position:
	"""The group's rooms, folios and money as they stand now."""

	def __init__(self, group: str):
		g = frappe.db.get_value("Group Booking", group, ["master_reservation", "company"], as_dict=True)
		self.group, self.main_name = group, g.master_reservation
		# a company pays its group's bill: there a guest's money is for it only when
		# it was paid ahead
		from kamra.folio import _company_pays
		self.rooms = {r.name: r for r in frappe.get_all(
			"Reservation", filters={"group_booking": group}, order_by="creation asc, name asc",
			fields=["name", "property", "status", "amount_after_tax", "pays_own_charges", "group_booking",
			        "company", "ota_collect"])}
		self.by_company = bool(g.company and self.rooms and _company_pays(
			g.company, "Room", next(iter(self.rooms.values())).property))
		self.on_credit = bool(g.company and frappe.db.get_value("Corporate Account", g.company, "credit_allowed"))
		self.kinds = ("Advance",) if self.by_company else ()
		# the rooms the group's bill pays, the main one too
		self.covered = {n: r for n, r in self.rooms.items() if paid_by_group(r)}
		names = list(self.rooms) or [""]
		rows = frappe.get_all("Folio", or_filters={"reservation": ("in", names), "group_booking": group}, filters={
			"folio_type": ("in", ("Guest", "Group")), "status": ("!=", "Closed")},
			fields=["name", "reservation", "folio_type", "group_booking", "balance"], order_by="creation asc")
		lines: dict = {}
		for p in frappe.get_all("Folio Payment", filters={
				"parenttype": "Folio", "parent": ("in", [f.name for f in rows] or [""])}, order_by="idx asc",
				fields=["name", "parent", "payment_kind", "mode", "amount", "reference", "refund_of"]):
			lines.setdefault(p.parent, []).append(p)
		self.bill, self.own = None, {}
		for f in rows:
			folio = _Folio(f, lines.get(f.name, []))
			if f.folio_type == "Guest":
				self.own[f.reservation] = folio  # the newest one
			elif f.group_booking == group:
				self.bill = folio
		self.held = {d.reservation: flt(d.balance) for d in frappe.get_all(
			"Security Deposit", filters={"reservation": ("in", names), "balance": (">", 0)},
			fields=["reservation", "balance"])}
		self.main = self.rooms.get(self.main_name)
		for n in self._given_as_voucher():
			self.own.pop(n, None)
		self.payer = self.own.get(self.main_name)
		billed = dict(frappe.db.sql(
			"SELECT fc.reservation, SUM(fc.total) FROM `tabFolio Charge` fc WHERE fc.parenttype = 'Folio'"
			" AND fc.reservation IN %(names)s AND " + NOT_VOIDED + " AND " + IN_BOOKING_TOTAL
			+ " GROUP BY fc.reservation", {"names": names}))
		self.to_bill = {}
		for r in self.rooms.values():
			# not to the cent: the nights already there may end in part of one, and
			# with what is left they make the booking's total (folio._booked_rounding)
			left = round(flt(r.amount_after_tax) - flt(billed.get(r.name)), 6) if r.status in LIVE else 0.0
			self.to_bill[r.name] = left if abs(left) > ROUNDING else 0.0
		self.on_bill = {n: flt(t) for n, t in frappe.db.sql(
			"SELECT reservation, SUM(total) FROM `tabFolio Charge` WHERE parent = %s AND charge_type IN %s"
			" GROUP BY reservation", (self.bill.name, tuple(_ROOM_CHARGES)))} if self.bill else {}

	def _given_as_voucher(self) -> list:
		"""The rooms cancelled whose money was given as a credit note
		(api._do_cancel): there is none left on their folio."""
		return [r.name for r in self.rooms.values() if r.status == "Cancelled" and frappe.db.exists(
			"Discount Voucher", {"property": r.property, "voucher_code": ("like", f"CN-{r.name.split('-')[-1]}-%")})]

	def pays(self) -> bool:
		"""Is there money of some for others here? If not, each folio is on its own.
		Money on the bill of rooms that all pay their own is nobody's: it is over."""
		return bool(self.covered or self.main or (self.bill and self.bill.credit()))

	def needs(self) -> float:
		"""What the group's bill still needs to pay all its rooms, the nights to
		come too; below 0, what it has over."""
		return round((self.bill.balance if self.bill else 0.0) + sum(self.to_bill[n] for n in self.covered), 2)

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
		return max(0.0, min(folio.credit(self.held.get(r.name, 0.0), self.kinds), round(nights - came, 2)))

	def lacks(self) -> float:
		"""`needs`, once the rooms' own money pays theirs."""
		return round(self.needs() - sum(self._for_itself(r) for r in self._others()), 2)

	def fees(self) -> list:
		"""The folios of the rooms the group pays that will not come."""
		return [self.own[r.name] for r in self.covered.values() if r.status in ENDED and r.name in self.own]

	def payer_has(self) -> float:
		"""What the main room can pay for the others: not its own nights, when they
		are not the group's."""
		if not self.payer:
			return 0.0
		has = self.payer.credit(self.held.get(self.main_name, 0.0), self.kinds)
		return max(0.0, round(has - (0.0 if self.main_name in self.covered else self.to_bill[self.main_name]), 2))

	def next_move(self, ahead: bool = False) -> tuple | None:
		"""(folio, the other folio, whose, amount, {mode: amount there is}, back?):
		the next thing to put in its place. `back`: from the other to the first.
		`ahead`: also what waits for a guest to arrive, as it will be in the end."""
		bill, payer, main = self.bill, self.payer, self.main
		for f in self.fees():  # a fee taken off: its money goes back where it was
			for source, whose in ((payer, self.main_name), (bill, bill and bill.name)):
				x = min(-f.balance, f.came_from(whose)) if source and source is not f else 0.0
				if x >= CENT:
					return source, f, whose, x, f.by_mode(f"{ADVANCE_FROM} {whose}"), True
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
		if ahead or (main.status not in TO_COME and (bill or main.status in ENDED)):
			x = min(lacks, self.payer_has())
			if x >= CENT:
				return payer, bill, self.main_name, x, payer.by_mode(kinds=self.kinds), False
		unpaid = [f for f in unpaid if f is not payer]
		if unpaid:
			x = min(self.payer_has() - max(0.0, lacks), unpaid[0].balance)
			if x >= CENT:
				return payer, unpaid[0], self.main_name, x, payer.by_mode(kinds=self.kinds), False
		return None

	def in_the_end(self) -> "Position":
		"""This position with every guest arrived and the money in its place."""
		if not self.bill:  # opened with the first night
			self.bill = _Folio(frappe._dict(name="", balance=0.0, reservation=None), [])
		for _i in range(4 * len(self.rooms) + 4):
			move = self.next_move(ahead=True) if self.pays() else None
			if not move:
				break
			source, target, whose, x, _modes, back = move
			for f, amount in ((source, x if back else -x), (target, -x if back else x)):
				f.take(amount)
			target.came[whose] = round(target.came_from(whose) + (-x if back else x), 2)
		return self

	def over(self) -> list[tuple[str, str, float]]:
		"""[(booking, folio, what it has to give back)] once everything the group
		costs is paid, the nights to come too. Read it from `in_the_end`."""
		out = []
		if self.bill and self.bill.name:
			x = min(-self.needs(), self.bill.credit())
			if x > ROUNDING:
				out.append((self.main_name or self.bill.reservation, self.bill.name, x))
		for n, f in self.own.items():
			if n in self.covered or n == self.main_name:
				x = f.credit(self.held.get(n, 0.0))
				if n not in self.covered:
					x -= self.to_bill[n]
				if x > ROUNDING:
					out.append((n, f.name, round(x, 2)))
		return out

	def due(self) -> dict:
		"""{room to come the group pays: what is still to pay for it}: its extras
		and its part of what the group lacks; with a main room that still comes or
		is in, all of it is the main room's and the others' is 0. Read it from
		`in_the_end`."""
		lacks = 0.0 if self.on_credit else max(0.0, self.needs())
		main = self.main_name if self.main and self.main.status in LIVE else None
		out = {}
		for n, r in reversed(self.covered.items()):
			if r.status in TO_COME:
				paid = self.bill.came_from(n) if n != self.main_name else 0.0
				part = lacks if n == main else 0.0 if main else min(
					lacks, max(0.0, self.to_bill[n] + flt(self.on_bill.get(n)) - paid))
				lacks = round(lacks - part, 2)
				out[n] = round(part + max(0.0, self.own[n].balance if n in self.own else 0.0), 2)
		return out


	def unpaid_fees(self) -> list:
		"""The fees of the rooms that will not come that the group's money did not pay."""
		return [f for f in self.fees() if f.balance >= CENT]

	def settles(self, name: str) -> float:
		"""What is settled of the group's bill, and of the fees nobody paid, when this
		room leaves: all of it with the last one, unless a company takes it on credit."""
		if any(r.status in LIVE for n, r in self.covered.items() if n != name):
			return 0.0
		left = round(self.needs() + sum(f.balance for f in self.unpaid_fees()), 2)
		return left if left < -CENT or (left > CENT and not self.on_credit) else 0.0


def in_the_end(group: str | None) -> Position | None:
	"""What the group will have over or owe. None: each room is on its own."""
	if not group:
		return None
	position = Position(group)
	return position.in_the_end() if position.pays() else None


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
	# a booking is always locked before its folio
	frappe.db.get_value("Reservation", position.main_name or position.bill.reservation, "name", for_update=True)
	for name in sorted(f.name for f in (position.bill, *position.own.values()) if f):
		frappe.db.get_value("Folio", name, "name", for_update=True)
	moved = False
	for _i in range(4 * len(position.rooms) + 4):
		move = position.next_move()
		if not move:
			break
		_move(group, *move)
		moved, position = True, Position(group)
	return moved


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
	"""`settle` for the group of a folio."""
	return settle(group_of(folio))


def on_reservation_update(doc, method=None) -> None:
	"""A room of the group ended, or costs something else."""
	before = doc.get_doc_before_save()
	if not doc.get("group_booking") or not before:
		return
	if (doc.status != before.status and doc.status in (*ENDED, "Checked Out")) \
			or abs(flt(doc.amount_after_tax) - flt(before.amount_after_tax)) >= CENT:
		settle(doc.group_booking)


def fees_left(group: str, fields: list) -> list:
	"""The folios of the fees of a group's rooms that will not come that are still
	to pay: the last room to leave settles them with the group's bill."""
	position = Position(group)
	names = [f.name for f in position.unpaid_fees()] if position.pays() else []
	return frappe.get_all("Folio", filters={"name": ("in", names)}, fields=fields,
	                      order_by="creation asc") if names else []


def settled_with(res) -> bool:
	"""Is the group's bill settled when this room leaves? Yes for the last of the
	rooms it pays: no other is in house or still to come."""
	return paid_by_group(res) and not any(paid_by_group(r) for r in frappe.get_all(
		"Reservation", filters={"group_booking": res.group_booking, "name": ("!=", res.name), "status": ("in", LIVE)},
		fields=["name", "property", "pays_own_charges", "group_booking", "company", "ota_collect"]))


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
	src = frappe.get_doc("Folio", source.name)
	dst = frappe.get_doc("Folio", target.name if target else open_group_folio(group))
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
		doc.save(ignore_permissions=True)
	for doc, row in rows:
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
