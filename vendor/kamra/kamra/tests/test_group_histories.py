"""A group's money, on stories nobody wrote: random ones, with a fixed seed.

Each story is a group of 2 to 4 rooms and 4 to 10 things that may happen to it in
any order: money taken on any of its bills or by the main room's payment link,
guests arriving, nights, extras, cancellations, no-shows, fees taken off, other
dates, what the list on Today says done in whole or in part. Its rooms may wait
for their money, and be priced by the night with cents and a tax of 10%: then
what was booked, billed and paid are the same to the cent, also for a room that
leaves early after a night whose total ends in half a cent. One room may be sold by Booking.com and charged to its
virtual card, with a night the hotel adds and its guest pays: the card pays what the platform sold, the guest their
own. Then everybody leaves, paying or being paid what the check-out asks for. After every step, and at the end, the books are worked out
apart (Story.books) and compared to the cent with what the screens say."""

from __future__ import annotations

import json
import random
import re
from collections import Counter
from contextlib import nullcontext
from decimal import ROUND_HALF_UP, Decimal
from unittest.mock import patch

import frappe
from frappe.utils import flt

from kamra import api, channel_payments, checkin, checkout, ledger, night_audit, payments
from kamra.folio import BOOKING_CHARGES, open_folio, post_remaining_nights, post_room_night, voided_rows
from kamra.group_deposit import deposit_state
from kamra.tests.audit_fixtures import TODAY, AuditTestCase, d, make_property, make_room, make_room_type
from kamra.tests.test_bill_settlement import _corp
from kamra.tests.test_billing_approvals_split import set_setting

PROP = "UT Group Stories Hotel"
KINDS = ("main", "bill", "company", "credit")
TO_COME = ("Confirmed", "Pending Payment", "Held")
ENDED = ("Cancelled", "No Show")
# stories that did not add up once, told every time
FOUND = {"main": (15, 29, 33, 7220, 7236), "bill": (11, 1116, 1121, 1381, 1543), "company": (20,), "credit": (16,)}
# and once a room left early after a night whose price ends in 5 cents (Story.early)
FOUND_EARLY = {"main": (1143, 1524), "bill": (27, 55, 1063, 1184), "company": (12, 23), "credit": (21, 1001, 1040, 1359, 1394)}
# and once a guest paid their own on a room charged to Booking.com's virtual card (Story.card, HR-461g),
# or the card was charged from the bill by another amount than its part (review 2i, I-1), or a guest's night
# was paid by card next to the card charged from the bill (2i: told apart by amounts, not by the card's mark)
FOUND_CARD = {"main": (71, 143, 1270), "bill": (21, 37, 43, 60, 1132), "company": (1005,), "credit": (1148, 1176, 1361)}
# what the desk refuses by its rules; any other refusal is wrong
FORESEEN = (
	"The night audit has run since this check-in",  # undo an arrival after a night was billed
	"collected this stay: the platform makes any refund",  # other dates that take a platform's nights
)
OK = 0.021  # a room's nights, each rounded, and a voucher's cents


class Wrong(Exception):
	"""The money is not where, or what, it has to be."""


class Story:
	"""One group, told from its seed."""

	def __init__(self, case, kind: str, seed: int):
		self.case, self.kind, self.seed, self.r = case, kind, seed, random.Random(f"{kind}{seed}")
		self.told, self.n, self.today = [], 0, 0
		self.extras, self.fees, self.guests_own = {}, {}, 0.0
		# what a room that left early with a charge for its nights was booked for before: what it costs
		self.before = {}
		# and one charged for more nights than it left: it costs its bill
		self.charged_for = set()
		# the fees some room of the group left after: one of them could have paid it
		self.left_after = set()
		r = self.r
		case.day(0)
		rows = [{"room_type": r.choice(case.types), "count": 1, "adults": 2} for _i in range(r.choice((2, 3, 3, 4)))]
		# prices typed by the night, with cents: each night's tax may leave half a cent
		self.cents = r.random() < 0.3
		# half of them, by a draw of their own (the other stories stay as they were): a room leaves after
		# its first night, whose price ends in 5 cents, so the shorter stay's total ends in half a cent
		self.early = self.cents and seed not in FOUND.get(kind, ()) and random.Random(f"early{kind}{seed}").random() < 0.5
		for row in rows if self.cents else ():
			row["room_type"] = case.taxed
			row["night_prices"] = [{"date": d(n), "price": round(r.uniform(150, 999), 2)} for n in (0, 1)]
			if self.early:
				row["night_prices"][0]["price"] = round(int(row["night_prices"][0]["price"] * 10) / 10 + 0.05, 2)
		more = {"main": {"master_index": r.randrange(len(rows))}, "company": {"company": case.plain},
		        "credit": {"company": case.credit}}.get(kind, {})
		out = api.create_group_booking(PROP, f"UT Story {seed}", d(0), d(2), rows, guest_name="UT Story",
		                               phone="+910000045611", **more)
		self.g, self.stays = out["group_booking"], out["created"]
		# the rooms may wait for their money, as the desk books them
		waits = kind in ("main", "bill") and r.random() < 0.4
		for x in self.stays:
			if self.of(x) in TO_COME[1:] and not waits:
				api.confirm_pending_reservation(x)
			if r.random() < 0.2 and not self.cents:
				# the voucher is the booking's `voucher` (a link to it): it prices the nights and is taken off
				res = frappe.get_doc("Reservation", x)
				res.voucher = case.voucher
				res.save(ignore_permissions=True)
				if not flt(self.of(x, "discount_amount")) > 0:
					raise AssertionError(f"the voucher took nothing off room {self.stays.index(x)}")
		main = self.main()
		others = [x for x in self.stays if x != main]
		self.own, self.platform = set(), set()
		if r.random() < 0.2 and kind != "credit":
			self.own.add(r.choice(others))
			api.set_pays_own_charges(next(iter(self.own)), 1)
		if r.random() < 0.15:
			self.platform.add(r.choice([x for x in others if x not in self.own] or others))
			frappe.db.set_value("Reservation", next(iter(self.platform)), {
				"ota_collect": "OTA", "source": "OTA", "channel": "Airbnb", "ota_ref": "UT1"})
		# by a draw of its own (the other stories stay as they were): a room sold by Booking.com, which the
		# hotel charges to its virtual card at check-out; the hotel may add it a night its guest pays with
		# their own money, and the guest may leave early. The card pays what the platform sold, never the
		# guest's own, nor the guest what the platform sold (HR-461g, C4 of LOTE 33)
		self.card, self.sold = set(), {}
		cards = self.cards = random.Random(f"card{kind}{seed}")
		self.card_early = False
		if cards.random() < 0.25 and (pool := [x for x in others if x not in self.own | self.platform]):
			x = cards.choice(pool)
			self.card.add(x)
			self.platform.add(x)
			self.sold[x] = flt(self.of(x, "amount_after_tax"))
			frappe.db.set_value("Reservation", x, {
				"ota_collect": "Virtual card", "source": "OTA", "channel": "Booking.com", "ota_ref": "UT2",
				"ota_sent": json.dumps({"check_in": d(0), "check_out": d(2), "total": self.sold[x],
				                        "currency": frappe.db.get_value("Property", PROP, "currency")})})
			self.card_early = cards.random() < 0.5
			self.told.append(f"{self.i(x)} on Booking.com's virtual card {self.sold[x]}"
			                 + (", leaves early" if self.card_early else ""))
		self.own |= self.platform
		# a room leaving early is charged for its nights, and one of them may have its total typed as one
		# (as a platform's comes): it costs what was booked, to the cent (HR-461f, 2h)
		typed = random.Random(f"typed{kind}{seed}")
		set_setting(PROP, "early_departure_fee", typed.choice(("All Nights", "One Night")) if self.early else "None")
		self.typed = None
		if self.early and typed.random() < 0.7 and (hotel := [y for y in self.stays if y not in self.platform]):
			x = self.typed = typed.choice(hotel)  # a platform's total changes only there
			was = flt(self.of(x, "amount_after_tax"))
			api.set_stay_total(x, float(int(was)), seen_total=was, reason="UT typed")
			self.told.append(f"{self.i(x)} typed {float(int(was))}")
		self.told.append(f"{len(rows)} rooms {[flt(self.of(x, 'amount_after_tax')) for x in self.stays]}"
		                 + (f", main {self.i(main)}" if main else "")
		                 + (f", own {[self.i(x) for x in self.own]} platform {[self.i(x) for x in self.platform]}"
		                    if self.own else ""))

	# --- what there is -----------------------------------------------------

	def of(self, x, field="status"):
		return frappe.db.get_value("Reservation", x, field)

	def i(self, x):
		return self.stays.index(x)

	def main(self):
		return frappe.db.get_value("Group Booking", self.g, "master_reservation")

	def bill(self):
		return api.group_master_folio(self.g)["folio"]

	def folio(self, x):
		return frappe.db.get_value("Folio", {"reservation": x, "folio_type": "Guest"}, "name", order_by="creation desc")

	def some(self, *statuses):
		return [x for x in self.stays if self.of(x) in statuses]

	def paid_on(self, x):
		return flt(frappe.db.sql("SELECT SUM(payments_total) FROM tabFolio WHERE folio_type = 'Guest' AND reservation = %s", x)[0][0])

	def gave(self, x):
		"""What was paid on a room's own folio, wherever the money is now."""
		return flt(frappe.db.sql(
			"""SELECT SUM(p.amount) FROM `tabFolio Payment` p JOIN tabFolio f ON f.name = p.parent
			   WHERE f.folio_type = 'Guest' AND f.reservation = %s AND IFNULL(p.reference, '') NOT LIKE 'Advance %%'""", x)[0][0])

	def paid_on_bill(self):
		return flt(frappe.db.sql("SELECT SUM(payments_total) FROM tabFolio WHERE folio_type = 'Group' AND group_booking = %s", self.g)[0][0])

	def cost(self, x):
		"""A room's nights, or its fee: what the hotel keeps for it, extras apart."""
		if self.of(x) in ENDED:
			return self.fees.get(x, 0.0)
		if x in self.before:
			return self.before[x]
		if x in self.charged_for:
			# priced by the night: its nights and the charge, rounded once, as its invoice says
			return float(Decimal(str(flt(frappe.db.sql(
				"""SELECT SUM(total) FROM `tabFolio Charge` WHERE reservation = %s AND charge_type IN %s""",
				(x, (*BOOKING_CHARGES, "Early Departure")))[0][0]))).quantize(Decimal("0.01"), ROUND_HALF_UP))
		if x in self.platform:
			# nights a platform was paid for stay paid when the guest leaves early (HR-448c, G-2)
			# (a virtual card's is charged here, at check-out: what it was sold for until then)
			return (0.0 if x not in self.card else flt(self.of(x, "amount_after_tax"))) if self.of(x) in TO_COME else max(
				flt(self.of(x, "amount_after_tax")), round(self.charged(x) - self.extras.get(x, 0.0), 2))
		return flt(self.of(x, "amount_after_tax"))

	def card_share(self, x):
		"""What the virtual card pays of a room's stay: what the platform sold, never more than the stay costs."""
		return round(min(self.sold[x], self.cost(x)), 2)

	def card_paid(self, x):
		"""What the desk charged to the virtual card, on check-out's own line or from the bill (both carry its
		mark), less what went back to it."""
		rows = frappe.db.sql(
			"""SELECT p.name, p.amount, p.idempotency_key, p.refund_of FROM `tabFolio Payment` p
			   JOIN tabFolio f ON f.name = p.parent WHERE f.folio_type = 'Guest' AND f.reservation = %s""", x, as_dict=True)
		mine = {p.name for p in rows if str(p.idempotency_key or "").startswith(channel_payments.VIRTUAL_CARD_KEY)}
		return round(sum(flt(p.amount) for p in rows if p.name in mine or p.refund_of in mine), 2)

	def card_over(self, x):
		"""What the virtual card was charged beyond its part: it goes back to the card, whatever the guest owes."""
		return max(0.0, round(self.card_paid(x) - self.card_share(x), 2)) if x in self.card else 0.0

	def guest_over(self, x):
		"""What the guest of a card room paid beyond their own part (their nights and extras past what
		the platform sold): it goes back to them once the card is charged."""
		own = self.cost(x) + self.extras.get(x, 0.0) - self.card_share(x)
		return round(max(0.0, self.paid_on(x) - self.card_paid(x) - own), 2)

	def together(self):
		"""Does the group pay its rooms? If not, each room is on its own."""
		return bool(self.kind == "credit" or self.main() or frappe.db.get_value("Group Booking", self.g, "bill_pays_rooms"))

	def books(self) -> dict:
		"""What was paid, what it costs, and what is over, at least and at most: the
		extras of a guest may be unpaid while the group has money to be given back."""
		least = most = lacks = 0.0
		alone = set(self.stays) if not self.together() else self.own
		for x in alone:
			over = self.paid_on(x) - self.cost(x) - self.extras.get(x, 0.0)
			# what is over on the virtual card pays nothing of the guest's: each on its own (HR-513c)
			back = max(0.0, over, self.card_over(x))
			least, most = least + back, most + back
			lacks += back - over
		if len(alone) < len(self.stays) or self.paid_on_bill():
			rest = [x for x in self.stays if x not in alone]
			over = self.paid_on_bill() + sum(self.paid_on(x) - self.cost(x) for x in rest)
			extras = sum(self.extras.get(x, 0.0) for x in rest)
			least += max(0.0, over - extras - self.guests_own)
			# what a guest paid beyond their own nights and extras is theirs, whatever the group owes
			theirs = sum(max(0.0, self.gave(x) - self.cost(x) - self.extras.get(x, 0.0)) for x in rest if x != self.main())
			most += max(0.0, over, theirs) + self.guests_own
			lacks += max(0.0, extras - over) + theirs + self.guests_own
		paid = self.paid_on_bill() + sum(map(self.paid_on, self.stays))
		cost = sum(self.cost(x) + self.extras.get(x, 0.0) for x in self.stays)
		return {"paid": round(paid, 2), "cost": round(cost, 2), "least": round(least, 2), "most": round(most, 2),
		        "lacks": round(lacks, 2)}

	def listed(self) -> list:
		return [x for x in channel_payments.to_collect(PROP)["rows"] if x["state"] == "refund" and x["name"] in self.stays]

	# --- what may happen ---------------------------------------------------

	def take(self, folio, amount):
		self.n += 1
		how = self.r.choice(("cash", "link", "pesos"))
		early = self.of(frappe.db.get_value("Folio", folio, "reservation")) in TO_COME
		if how == "link":
			payments.settle_payment_link(folio, f"l{self.n}{folio}", amount, reference=f"pay{self.n}{folio}")
		else:
			pesos = {"currency": "UYU"} if how == "pesos" else {}
			api.add_folio_payment(folio, "Cash", round(amount * 40, 2) if pesos else amount,
			                      kind="Advance" if early else "Payment", **pesos)
		return f"{amount} {how}"

	def pay(self):
		books, r = self.books(), self.r
		lacks = max(0.0, books["cost"] - books["paid"])
		amount = round(r.choice((lacks, lacks, lacks / 3, books["cost"] / 3, lacks + 137.5)), 2)
		where = r.choice(("bill", "bill", "main", "one"))
		if amount < 1:
			return None
		if where == "bill" and self.some(*TO_COME, "Checked In"):
			return f"on the bill {self.take(self.bill(), amount)}"
		main, live = self.main(), self.some("Confirmed", "Checked In")
		x = main if where == "main" and main in live else r.choice(live) if live else None
		if not x:
			return None
		if where == "one" or not main:
			amount = min(amount, round(flt(self.of(x, "amount_after_tax")) * r.choice((1, 1, 0.5, 1.25)), 2))
		if x in self.platform:
			return None
		if self.kind == "credit" and self.of(x) == "Checked In":
			self.guests_own += amount
		return f"on {self.i(x)} {self.take(open_folio(frappe.get_doc('Reservation', x)), amount)}"

	def card_night(self):
		"""The hotel adds a night to the card room: the platform did not sell it, the guest pays it."""
		x = next(iter(self.card), None)
		if not x or self.of(x) not in ("Confirmed", "Checked In") or str(self.of(x, "check_out_date")) != d(2):
			return None
		api.amend_stay(x, d(0), d(3), confirm_price=1)
		return f"{self.i(x)} to 3 nights, {flt(self.of(x, 'amount_after_tax'))}"

	def answer_asks(self, x):
		"""The desk answers on the booking whose a card payment taken without the virtual card's mark was, when
		it is asked (D-HR-169): here only the guest pays that way (card_guest_pays), with their own card."""
		for a in channel_payments.card_asks(frappe.get_doc("Reservation", x)):
			if not str(frappe.db.get_value("Folio Payment", a["payment"], "reference") or "").startswith("own"):
				raise Wrong(f"{self.i(x)}: asked whose card {a} was, not one the guest paid")
			channel_payments.answer_card_payment(a["payment"], 0)

	def card_from_the_bill(self):
		"""The desk charges the virtual card from the bill («Record payment» of Today opens it with the
		virtual card ticked: the card's mark), by its part, or by a little less (review 2i, I-1); or
		by a little more, saved before that was refused (HR-509c)."""
		x = next(iter(self.card), None)
		if not x or self.of(x) not in ("Confirmed", "Checked In") or self.card_paid(x):
			return None
		amount = round(self.sold[x] + self.cards.choice((-100, 0, 0, 100)), 2)
		self.n += 1
		self.answer_asks(x)  # Today opens the booking to answer first
		with patch("kamra.channel_payments.refuse_over_the_card") if amount > self.card_share(x) else nullcontext():
			api.add_folio_payment(open_folio(frappe.get_doc("Reservation", x)), "Card", amount, reference=f"vcc{self.n}",
			                      kind="Advance" if self.of(x) in TO_COME else "Payment",
			                      idempotency_key=f"{channel_payments.VIRTUAL_CARD_KEY}vcc{self.n}:{x}")
		return f"{self.i(x)} {amount}"

	def card_cut(self):
		"""Booking.com cuts the card room to one night before it arrives: the platform sold less."""
		x = next(iter(self.card), None)
		if not x or self.of(x) != "Confirmed" or str(self.of(x, "check_out_date")) != d(2):
			return None
		api.amend_stay(x, d(0), d(1), confirm_price=1)
		self.sold[x] = flt(self.of(x, "amount_after_tax"))
		frappe.db.set_value("Reservation", x, "ota_sent", json.dumps({
			"check_in": d(0), "check_out": d(1), "total": self.sold[x],
			"currency": frappe.db.get_value("Property", PROP, "currency")}))
		return f"{self.i(x)} to 1 night, {self.sold[x]}"

	def card_guest_pays(self):
		"""The guest of the card room pays their own part at the desk (the night added, the extras)."""
		x = next(iter(self.card), None)
		if not x or self.of(x) not in ("Confirmed", "Checked In"):
			return None
		amount = round(flt(self.of(x, "amount_after_tax")) + self.extras.get(x, 0.0) - self.sold[x]
		               - (self.paid_on(x) - self.card_paid(x)), 2)
		if amount < 1:
			return None
		# by their own card, unless it is what the platform sold to the cent: then it reads as the card's
		mode = "Cash" if abs(amount - self.sold[x]) < 0.01 or self.cards.random() < 0.3 else "Card"
		self.n += 1
		api.add_folio_payment(open_folio(frappe.get_doc("Reservation", x)), mode, amount, reference=f"own{self.n}",
		                      kind="Advance" if self.of(x) in TO_COME else "Payment")
		return f"{self.i(x)} {amount} {mode}"

	def main_link(self):
		"""The main room pays by its payment link, before arriving, for what its
		booking asks (the link the desk sends without an amount) or for the whole."""
		main = self.main()
		if not main or self.of(main) not in TO_COME or main in self.platform:
			return None
		group = [x for x in self.stays if x not in self.own and self.of(x) in TO_COME]
		asked = round(sum(flt(api._deposit_state(frappe.get_doc("Reservation", x))["due"]) for x in group), 2)
		whole = self.r.random() < 0.5
		amount = flt(api.stay_due(main)) if whole else None
		if (whole and amount < 1) or (not whole and not deposit_state(frappe.get_doc("Reservation", main))["due"]):
			return None
		link = api.deposit_payment_link(main, amount=amount)
		if not whole and not self.paid_on_bill() and not any(self.paid_on(x) for x in self.stays) \
				and abs(flt(link["amount"]) - asked) > OK:
			raise Wrong(f"the main room's link asks for {link['amount']}, its group for {asked}")
		self.n += 1
		payments.settle_payment_link(self.folio(main), link["link_id"], flt(link["amount"]), reference=f"pay{self.n}main")
		if waiting := [self.i(x) for x in group if self.of(x) in TO_COME[1:]]:
			raise Wrong(f"the main room paid {link['amount']} for the group, {waiting} still wait for it")
		return f"{link['amount']} {'whole' if whole else 'asked'}"

	def confirm(self, x=None):
		"""The desk confirms a room that waits, without its money."""
		x = x or self.r.choice(self.some(*TO_COME[1:]) or [None])
		if x:
			api.confirm_pending_reservation(x)
			return self.i(x)

	def arrive(self, x=None):
		x = x or self.r.choice(self.some("Confirmed") or [None])
		if x:
			api.check_in(x, room=self.case.room_of(x))
			return self.i(x)

	def night(self, x=None):
		x = x or self.r.choice(self.some("Checked In") or [None])
		if x and d(self.today) < str(self.of(x, "check_out_date")) and post_room_night(frappe.get_doc("Reservation", x), d(self.today)):
			return self.i(x)

	def next_day(self):
		if self.today or not self.some("Checked In"):
			return None
		for x in self.some("Checked In"):
			self.night(x)
		self.today = 1
		self.case.day(1)
		return ""

	def extra(self):
		x = self.r.choice(self.some("Checked In") or [None])
		if not x:
			return None
		total = self.charged(x)
		api.post_stay_charge(x, "Minibar", "UT water", self.r.choice((50, 33.33)))
		# as the folio adds them: two lines of 34.9965 are 69.993, not 70
		self.extras[x] = round(self.extras.get(x, 0.0) + self.charged(x) - total, 6)
		return f"{self.i(x)} {round(self.extras[x], 2)}"

	def charged(self, x):
		return flt(frappe.db.sql("SELECT SUM(grand_total) FROM tabFolio WHERE folio_type = 'Guest' AND reservation = %s", x)[0][0])

	def end(self, x=None, how=None):
		live = [x for x in self.stays if self.of(x) not in ENDED]
		x = x or self.r.choice(self.some("Confirmed", *TO_COME[1:]) or [None])
		if not x or len(live) < 2:
			return None
		waits = self.of(x) in TO_COME[1:]
		how = how or self.r.choice(("free", "late", "late") if waits else ("free", "late", "late", "no show"))
		# the policy: inside the 7 days, the whole stay; a platform's no-show, the platform's;
		# nothing for a booking nobody secured (a virtual card's no-show, the hotel's: it charges the card)
		fee = 0.0 if how == "free" or waits or (how == "no show" and x in self.platform - self.card) \
			else round(flt(self.of(x, "amount_after_tax")), 2)
		if how == "no show":
			night_audit.eod_mark_no_show(x)
		else:
			api.cancel_reservation(x, waive_fee=int(how == "free"))
		if abs(self.charged(x) - fee) > OK:
			raise Wrong(f"{self.i(x)} {how}: the fee is {self.charged(x)}, the policy says {fee}")
		self.fees[x] = fee
		return f"{self.i(x)} {how}, fee {fee}"

	def forgive(self):
		x = self.r.choice([x for x, fee in self.fees.items() if fee] or [None])
		if not x:
			return None
		folio = self.folio(x)
		doc = frappe.get_doc("Folio", folio)
		voided = voided_rows(doc)
		for c in [c for c in doc.charges if flt(c.amount) > 0 and c.name not in voided]:
			api.void_folio_charge(folio, c.name, "UT forgiven")
		if abs(self.charged(x)) > OK:
			raise Wrong(f"{self.i(x)} forgiven still costs {self.charged(x)}")
		self.fees[x] = 0.0
		return self.i(x)

	def other_dates(self):
		x = self.r.choice(self.some("Confirmed", "Checked In") or [None])
		if not x:
			return None
		nights = self.r.choice((1, 3)) if not self.today else 3
		api.amend_stay(x, d(0), d(nights), confirm_price=1)
		return f"{self.i(x)} to {nights} nights"

	def advance_bill(self):
		"""The folio's «Advance bill»: every night still to come, billed now."""
		x = self.r.choice(self.some("Confirmed", "Checked In") or [None])
		if x:
			return f"{self.i(x)} {ledger.force_advance_bill(x, 'entire')['nights_posted']}"

	def undo_arrival(self):
		x = self.r.choice(self.some("Checked In") or [None])
		if x:
			api.reverse_check_in(x, "UT wrong room")
			return self.i(x)

	def choose_main(self):
		x = self.r.choice([x for x in self.some("Confirmed", "Checked In") if x not in self.own] or [None])
		if not x or self.kind != "bill" or self.main():
			return None
		api.set_group_master(self.g, x)
		return self.i(x)

	def do_the_list(self, whole=False):
		rows = self.listed()
		for row in rows if whole else rows[:1]:
			amount = row["amount"] if whole or self.r.random() < 0.6 else round(row["amount"] / 2, 2)
			if amount >= 0.01:
				self.give(row["folio"], amount)
		return ", ".join(f"{self.i(x['name'])} {x['amount']} on {x['folio']}" for x in rows) or None

	def give(self, folio, amount):
		"""Give money back as the desk does: by the gateway, if it was paid there."""
		self.n += 1
		# what is over on the virtual card goes back to it: the bill proposes its line (FolioView, cardOver)
		over = next((p for p in api.folio_invoice(folio)["refundable"] if flt(p.get("over")) > 0), None) if self.card else None
		if over:
			api.refund_folio_payment(folio, min(amount, over["over"]), over["mode"], "UT over", payment_row=over["row"])
			amount = round(amount - over["over"], 2)
			if amount < 0.01:
				return
		doc = frappe.get_doc("Folio", folio)
		if amount > -flt(doc.balance) + 0.005:  # the desk's own button would refuse it
			from kamra.group_money import settle_folio
			settle_folio(folio)
		paid = [p for p in doc.payments if str(p.idempotency_key or "").startswith("gateway:")
		        and api._left_of_payment(doc, p) >= amount]
		if paid and self.r.random() < 0.6 and amount <= -flt(frappe.db.get_value("Folio", folio, "balance")) + 0.005:
			payments.record_gateway_refund(folio, payments.gateway_refund_reference(
				"refund", paid[0].reference, str(self.n)), amount, "Payment Link", "UT over")
		else:
			api.refund_folio_payment(folio, amount, "Cash", "UT over")

	def leave(self, x):
		books = self.books()
		if x in self.card:
			self.answer_asks(x)  # check-out sends the desk to the booking to answer first
		sheet = checkout.checkout_context(x)
		back, more = (round(sum(y["amount"] for y in sheet[k]), 2) for k in ("refunds", "collect"))
		# a card room's guest who paid over their own part gets it back once the card is charged its whole
		over = self.guest_over(x) if x in self.card else 0.0
		if back > books["most"] + OK:
			raise Wrong(f"check-out of {self.i(x)} gives back {back}, over {books}")
		if more > books["lacks"] + self.extras.get(x, 0.0) + over + OK:
			raise Wrong(f"check-out of {self.i(x)} asks for {more}, {books}")
		said = flt(api._stay_balance(x)["due"])
		# what the guest paid over waits for the card only while the card is still to charge: once it is
		# (from the bill, with its mark), check-out gives it back now and Today says so
		wait = over if sheet.get("virtual_card") else 0.0
		if self.case.figures and abs(said - (more - back - wait)) > OK:
			raise Wrong(f"Today says {said} of {self.i(x)}, its check-out {more - back}")
		if back or more:
			post_remaining_nights(frappe.get_doc("Reservation", x))
		card = sheet.get("virtual_card") if x in self.card else None
		if card:
			# the collect step: the card's part on its own line, marked as the card's, the rest the guest's
			self.collect_with_card(x, sheet["collect"], min(flt(card["amount"]), more), card["mode"] or "Card")
			sheet = checkout.checkout_context(x)  # the dialog loads it again
			back = round(sum(y["amount"] for y in sheet["refunds"]), 2)
			if sheet["collect"]:
				raise Wrong(f"check-out of {self.i(x)} still asks for {sheet['collect']} after the card")
		else:
			for y in sheet["collect"]:
				api.add_folio_payment(y["folio"], "Cash", y["amount"])
		for y in sheet["refunds"]:
			api.refund_folio_payment(y["folio"], y["amount"], y["mode"], "UT over",
			                         **({"payment_row": y["payment_row"]} if x in self.card and y.get("payment_row") else {}))
		api.check_out(x)
		if x in self.card:
			share, paid = self.card_share(x), self.card_paid(x)
			own = round(self.cost(x) + self.extras.get(x, 0.0) - share, 2)
			guest = round(self.paid_on(x) - paid, 2)
			if abs(paid - share) > OK or abs(guest - own) > OK:
				raise Wrong(f"{self.i(x)} on the virtual card: the card paid {paid} of the {share} the platform "
				            f"sold, the guest {guest} of their own {own}")
		if x not in self.own:
			self.left_after |= {y for y, fee in self.fees.items() if fee}
		return f"{self.i(x)}: pays {more}, gets {back}"

	def collect_with_card(self, x, collect, card, mode):
		"""Share the card's line and the guest's across the bills to collect, as splitPayment.allocate does."""
		self.n += 1
		lines = [(mode, card, f"{channel_payments.VIRTUAL_CARD_KEY}ut{self.n}")]
		rest = round(sum(y["amount"] for y in collect) - card, 2)
		lines += [("Cash", rest, f"ut{self.n}")] if rest > 0.009 else []
		need = [[y["folio"], round(y["amount"], 2)] for y in collect]
		rows, f = [], 0
		for how, todo, key in lines:
			while todo > 0.009 and f < len(need):
				take = round(min(todo, need[f][1]), 2)
				if take > 0:
					rows.append({"folio": need[f][0], "mode": how, "amount": take, "reference": f"ut{self.n}",
					             "kind": "Payment", "idempotency_key": f"{key}:{need[f][0]}"})
				todo, need[f][1] = round(todo - take, 2), round(need[f][1] - take, 2)
				if need[f][1] <= 0.009:
					f += 1
		api.add_folio_payments(rows)

	def leave_early(self, x=None):
		x = x or self.r.choice(self.some("Checked In") or [None])
		if not x or not self.today:
			return None
		if str(self.of(x, "check_out_date")) > d(self.today):
			plan = checkout.early_departure_plan(frappe.get_doc("Reservation", x))
			was = flt(self.of(x, "amount_after_tax"))
			api.early_departure(x, "UT early")
			if plan["fees"][plan["policy"]] > 0 and plan["unused_nights"] == 1:
				self.before[x] = was
			elif plan["fees"][plan["policy"]] > 0 and not frappe.db.get_value("Reservation", x, "auto_price"):
				# a total given as one: what was booked less what the nights forgiven were booked for
				gross = sum(flt(y["amount"]) * (1 + flt(y["tax_rate"]) / 100) for y in plan["lines"]["All Nights"])
				fee = sum(flt(y["amount"]) * (1 + flt(y["tax_rate"]) / 100) for y in plan["lines"][plan["policy"]])
				self.before[x] = round(was - float(Decimal(str(gross - fee)).quantize(Decimal("0.01"), ROUND_HALF_UP)), 2)
			elif plan["fees"][plan["policy"]] > 0:
				self.charged_for.add(x)
		return self.leave(x)

	# --- telling it --------------------------------------------------------

	def step(self, name, what, *args, must=False):
		frappe.db.savepoint("ut_step")
		keep = dict(self.extras), dict(self.fees), self.guests_own, self.today
		try:
			out = what(*args)
		except frappe.ValidationError as e:
			# the desk may refuse something: never to leave, nor what the list says
			frappe.db.rollback(save_point="ut_step")
			frappe.local.document_cache = {}
			self.extras, self.fees, self.guests_own, self.today = keep
			# what the desk refused, by step and reason, numbers and names apart
			self.case.refused[(name, re.sub(r"RES-\S+|FOLIO-\S+|\d[\d.,]*", "#", re.sub(r"<[^>]+>", "", str(e)))[:120])] += 1
			self.case.day(self.today)
			if must or name in ("leaves", "leaves early", "the list") or not any(f in str(e) for f in FORESEEN):
				raise Wrong(f"{name} refused: {e}") from e
			return
		except Wrong:
			self.told.append(name)
			raise
		if out is not None:
			self.told.append(f"{name} {out}")
			self.check()

	def untold(self) -> float:
		"""What the group's bill has in its favour that no room says: with more than one of those it pays still to leave
		(or, when it pays none and there is no main room, of all of them), none settles it, and the one that stays tells it
		(Position.told_on, 68N-9)."""
		live = [x for x in self.stays if self.of(x) in (*TO_COME, "Checked In")]
		paid = [x for x in live if x not in self.own]
		if len(paid) == 1 or (not paid and (self.main() in live or len(live) < 2)):
			return 0.0
		return max(0.0, -flt(frappe.db.get_value("Folio", {"folio_type": "Group", "group_booking": self.g, "status": "Open"}, "balance")))

	def check(self):
		"""What the screens say now, against the books."""
		books, rows = self.books(), self.listed()
		said = round(sum(x["amount"] for x in rows), 2)
		if said > books["most"] + OK or (self.together() and said < books["least"] - self.untold() - OK):
			raise Wrong(f"the list gives back {[(self.i(x['name']), x['amount']) for x in rows]}, {books}")
		if len({x["folio"] for x in rows}) < len(rows):
			raise Wrong(f"the same folio in two rows: {rows}")
		# the desk's screens of the group's bills open at every step
		api.group_folios(self.g)
		for x in self.stays:
			api.reservation_folios(x)
		for x in self.some("Confirmed", "Checked In") if self.together() and self.case.figures else ():
			if x in self.own:
				continue
			due = flt(api._stay_balance(x)["due"])
			bill = checkin.build_context(frappe.get_doc("Reservation", x))["billing"]
			if abs(flt(bill["balance_due"]) - max(0.0, due)) > OK:
				raise Wrong(f"of {self.i(x)} Today says {due}, the check-in {bill['balance_due']}")
			if due > books["lacks"] + self.extras.get(x, 0.0) + OK:
				raise Wrong(f"Today asks {self.i(x)} for {due}, {books}")

	def tell(self):
		r = self.r
		steps = [("pays", self.pay, 5), ("arrives", self.arrive, 4), ("night", self.night, 2), ("extra", self.extra, 1),
		         ("ends", self.end, 2.5), ("fee off", self.forgive, 1.5), ("dates", self.other_dates, 1),
		         ("leaves early", self.leave_early, 1), ("arrival undone", self.undo_arrival, 0.7),
		         ("advance bill", self.advance_bill, 0.8),
		         ("main room", self.choose_main, 0.4), ("the list", self.do_the_list, 2.5), ("next day", self.next_day, 1),
		         ("main's link", self.main_link, 1.5), ("confirms", self.confirm, 0.5)]
		if self.card:  # weights of their own: the other stories draw as they did
			steps += [("card night added", self.card_night, 1.5), ("card guest pays", self.card_guest_pays, 2),
			          ("card from the bill", self.card_from_the_bill, 1.5), ("card cut", self.card_cut, 0.7)]
		for _i in range(r.randint(4, 10)):
			name, what, _w = r.choices(steps, [w for *_s, w in steps])[0]
			self.step(name, what)
		for x in self.some(*TO_COME[1:]):  # still waiting: the desk confirms it, or it goes
			if r.random() < 0.5 and len([y for y in self.stays if self.of(y) not in ENDED]) > 1:
				self.step("ends", self.end, x, "free")
			else:
				self.step("confirms", self.confirm, x, must=True)
		for x in self.some("Confirmed"):  # who has not arrived does, or never will
			if r.random() < 0.3:
				self.step("ends", self.end, x, r.choice(("late", "no show")))
			if self.of(x) == "Confirmed":
				self.step("arrives", self.arrive, x, must=True)
		if self.early and self.today <= 1 and (inside := [x for x in self.some("Checked In")
		                                             if str(self.of(x, "check_out_date")) > d(1)]):
			# after its first night, one leaves early: its bills are what the shorter stay costs, to the cent
			if not self.today:
				for x in self.some("Checked In"):
					self.step("night", self.night, x)
				self.today = 1
				self.case.day(1)
			self.step("leaves early", self.leave_early, self.typed if self.typed in inside
			          else random.Random(f"early{self.kind}{self.seed}").choice(inside))
		x = next(iter(self.card), None)
		if self.card_early and self.today <= 1 and x and self.of(x) == "Checked In" \
				and str(self.of(x, "check_out_date")) > d(1):
			# after its first night, the card room leaves early
			if not self.today:
				for y in self.some("Checked In"):
					self.step("night", self.night, y)
				self.today = 1
				self.case.day(1)
			self.step("leaves early", self.leave_early, x)
		for day in (self.today, 1):
			if day >= self.today:
				for x in self.some("Checked In"):
					self.today = day
					self.case.day(day)
					self.step("night", self.night, x)
		for day in (1, 2, 3):
			self.today = max(self.today, day)
			self.case.day(self.today)
			inside = self.some("Checked In")
			r.shuffle(inside)
			for x in inside:
				if str(self.of(x, "check_out_date")) <= d(self.today):
					self.step("leaves", self.leave, x)
		self.finish()

	def finish(self):
		if self.some("Checked In", *TO_COME):
			raise Wrong("not everybody left")
		self.step("the list", self.do_the_list, True)
		if self.listed():
			raise Wrong(f"done, the list still says {self.listed()}")
		# what the day's close asks for, taken
		asked = [x for x in night_audit.check_departed_balances(PROP)["items"] if flt(x["balance"]) > 0]
		for x in asked:
			# a fee the group pays that no room of it was asked for, though one left after it
			stay = frappe.db.get_value("Folio", x["folio"], "reservation")
			if stay in self.left_after and stay not in self.own and self.together():
				raise Wrong(f"the fee of {self.i(stay)}, {x['balance']}, is asked for by the day's close, "
				            "not by the last room to leave")
			api.add_folio_payment(x["folio"], "Cash", x["balance"])
		if asked:
			self.told.append(f"the close asks for {[x['balance'] for x in asked]}")
			self.step("the list", self.do_the_list, True)
		rows = frappe.get_all("Folio", fields=["name", "folio_type", "balance", "status", "reservation"],
		                      or_filters={"reservation": ("in", self.stays), "group_booking": self.g})
		left = [(self.i(f.reservation), f.folio_type, f.balance) for f in rows if abs(flt(f.balance)) > 0.011]
		books = self.books()
		if left or abs(books["paid"] - books["cost"]) > OK:
			raise Wrong(f"at the end {books}, bills with money {left}")
		# no voucher: what was booked is what the bills say and what was paid, to the cent
		billed = round(sum(flt(x) for x in frappe.get_all("Folio", pluck="grand_total", or_filters={
			"reservation": ("in", self.stays), "group_booking": self.g})), 2)
		if self.cents and not (abs(books["paid"] - books["cost"]) < 0.005 and abs(billed - books["cost"]) < 0.005):
			raise Wrong(f"to the cent: booked {books['cost']}, billed {billed}, paid {books['paid']}")
		for f in rows:
			if f.status != "Closed":
				api.close_folio(f.name)
		if wrong := ledger.folio_reconciliation(PROP)["folios"]:
			raise Wrong(f"ledger: {wrong}")


class GroupHistoriesTestCase(AuditTestCase):
	properties = (PROP,)
	figures = True  # the figures of each screen too, not only the money

	def setUp(self):
		super().setUp()
		make_property(PROP, business_date=TODAY, booking_payment_mode="First night", country="India",
		              free_cancel_days=7, cancellation_fee="Full Stay")
		frappe.db.set_value("Property", PROP, {"no_show_charge": "Full Stay"})
		self.types = [make_room_type(PROP, "STD", base_price=1000), make_room_type(PROP, "DLX", base_price=833.33)]
		# a tax of 10% as Uruguay's: on prices with cents, half a cent a night
		self.taxed = make_room_type(PROP, "IVA", base_price=1000, tax_percent=10)
		self.rooms = {t: [make_room(PROP, t, f"{i}0{n}") for n in range(1, 5)]
		              for i, t in enumerate((*self.types, self.taxed), 1)}
		set_setting(PROP, "early_departure_fee", "None")
		self.day(0)
		self.refused = Counter()
		ledger.upsert_exchange_rate(PROP, "UYU", 0.025, 0.025)
		if not frappe.db.exists("Payment Gateway Settings", {"property": PROP}):  # the desk's payment links
			frappe.get_doc({"doctype": "Payment Gateway Settings", "property": PROP, "gateway": "Razorpay",
			                "enabled": 1, "test_mode": 1}).insert(ignore_permissions=True)
		self.plain, self.credit = _corp("UT Stories Plain", 0), _corp("UT Stories Credit", 1)
		# valid since before the real today: the booking checks it against the real date, not the story's
		self.voucher = frappe.get_doc({
			"doctype": "Discount Voucher", "property": PROP, "voucher_code": "UTSTORY7", "discount_type": "Percent",
			"value": 7, "valid_from": "2020-01-01", "valid_to": d(30), "max_uses": 0}).insert(ignore_permissions=True).name

	def day(self, n):
		self.now = n
		if not getattr(self, "pinned", None):
			from unittest.mock import patch
			self.pinned = True
			for m in ("folio", "business_date", "ledger", "checkin", "checkout", "api"):
				self._stack.enter_context(patch(f"kamra.{m}.nowdate", side_effect=lambda: d(self.now)))
		frappe.db.set_value("Property", PROP, "business_date", d(n))
		frappe.clear_document_cache("Property", PROP)
		if getattr(self, "refused", None) is not None:  # pesos are taken at the day's rate
			ledger.upsert_exchange_rate(PROP, "UYU", 0.025, 0.025)

	def room_of(self, stay):
		"""A room no other stay has: its own, if it was given one."""
		taken = set(frappe.get_all("Reservation", filters={"property": PROP, "name": ("!=", stay), "room": ("is", "set"),
		                                                   "status": ("in", (*TO_COME, "Checked In"))}, pluck="room"))
		kind, mine = frappe.db.get_value("Reservation", stay, ["room_type", "room"])
		free = mine if mine and mine not in taken else next(r for r in self.rooms[kind] if r not in taken)
		frappe.db.set_value("Room", free, {"housekeeping_status": "Clean", "occupancy_status": "Vacant"})
		return free

	def tell(self, kind, seeds, show=print):
		"""The stories of these seeds; how many do not add up."""
		bad = 0
		for seed in seeds:
			frappe.db.savepoint("ut_story")
			story = None
			try:
				story = Story(self, kind, seed)
				story.tell()
			except Wrong as e:
				bad += 1
				show(f"WRONG {kind} {seed}: {' > '.join(story.told)}\n      {str(e)[:600]}")
			except Exception as e:
				import traceback
				bad += 1
				show(f"BROKEN {kind} {seed}: {' > '.join(story.told) if story else ''}\n      {type(e).__name__} "
				     f"{str(e)[:200]} {traceback.format_exc()[-900:]}")
			frappe.db.rollback(save_point="ut_story")
			frappe.local.document_cache = {}
		return bad

	def stories(self, kind):
		wrong: list = []
		self.tell(kind, (*range(11), *FOUND.get(kind, ()), *FOUND_EARLY.get(kind, ()), *FOUND_CARD.get(kind, ())),
		          wrong.append)
		self.assertEqual(wrong, [], "\n".join(wrong))

	def test_the_card_and_the_groups_bill_both_have_money_over(self):
		"""The group's bill hangs from the room on the virtual card: the list says what goes back from
		each, the card's 100 too though its guest owes 930 (HR-513e); the bill's, on the one that stays (68N-9)."""
		s = Story(self, "company", 5134)
		s.cards = frappe._dict(choice=lambda _amounts: 100)  # charged to the card beyond its part
		s.card_from_the_bill()
		s.card_night()
		books = s.books()
		api.add_folio_payment(s.bill(), "Cash", round(books["cost"] - books["paid"], 2), kind="Advance")
		self.assertEqual([x["amount"] for x in s.listed()], [100])
		s.check()
		s.do_the_list(whole=True)
		card = next(iter(s.card))
		self.assertEqual((s.listed(), s.card_paid(card)), ([], s.card_share(card)))
		for x in s.stays:
			if x != card:
				api.cancel_reservation(x, reason="UT")
		self.assertEqual([(x["name"], x["folio"], x["amount"]) for x in s.listed()], [(card, s.bill(), 830)])

	def test_the_main_room_pays(self):
		self.stories("main")

	def test_the_bill_pays(self):
		self.stories("bill")

	def test_a_company_without_credit(self):
		self.stories("company")

	def test_a_company_with_credit(self):
		self.stories("credit")
