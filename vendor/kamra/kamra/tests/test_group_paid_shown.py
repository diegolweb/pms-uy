"""What a group's room shows as paid is money that came in (HR lote 45).

A main room that pays the nights of the others, or a company on credit, is not
money in: that part is `covered`, the main room's due holds it as `for_others`,
and neither the desk's "it is not cancelled on its own" nor the no-show's hold of
a paid stay reads it as paid. What is due, and the money's moves, are as they were."""

from __future__ import annotations

from unittest.mock import patch

import frappe
from frappe.utils import flt

from kamra import api, books, channel_payments, checkin, checkout, ledger, payment_receipt
from kamra.folio import open_folio, post_remaining_nights, post_room_night
from kamra.group_deposit import deposit_state
from kamra.group_money import Position
from kamra.no_show import _paid_in_full
from kamra.tests.audit_fixtures import (
	TODAY,
	AuditTestCase,
	d,
	make_property,
	make_reservation,
	make_room,
	make_room_type,
)
from kamra.tests.test_bill_settlement import _corp

PROP = "UT Group Paid Shown"
MODULES = ("kamra.folio", "kamra.business_date", "kamra.ledger", "kamra.checkin", "kamra.api", "kamra.books")


class GroupPaidShownTestCase(AuditTestCase):
	properties = (PROP,)

	def setUp(self):
		super().setUp()
		make_property(PROP, business_date=TODAY, booking_payment_mode="First night", country="India",
		              free_cancel_days=7, cancellation_fee="Full Stay")
		self.rt = make_room_type(PROP, "STD", base_price=1000)
		self.rooms = [make_room(PROP, self.rt, n) for n in ("101", "102")]
		self.at(d(0), *MODULES)

	def group(self, nights=2, **kw):
		"""Two rooms, waiting for their money as the desk books them."""
		out = api.create_group_booking(PROP, "UT Paid Shown", d(0), d(nights), [{"room_type": self.rt, "count": 2, "adults": 2}],
		                               guest_name="UT Paid Shown", phone="+910000045699", **kw)
		self.assertEqual(len(out["created"]), 2, out["skipped"])
		self.g = out["group_booking"]
		self.bill = api.group_master_folio(self.g)["folio"]
		return out["created"]

	def cost(self, *names):
		return round(sum(flt(frappe.db.get_value("Reservation", n, "amount_after_tax")) for n in names), 2)

	def money(self, name):
		m = api._stay_balance(name)
		return {k: round(flt(m.get(k)), 2) for k in ("paid", "covered", "due", "for_others")}

	def test_nobody_paid(self):
		main, b = self.group(master_index=0, master_pays="Room only")
		self.assertEqual(self.money(b), {"paid": 0.0, "covered": self.cost(b), "due": 0.0, "for_others": 0.0})
		self.assertEqual(api._stay_balance(b)["covered_by"], {"reservation": main})
		self.assertEqual(self.money(main), {"paid": 0.0, "covered": 0.0, "due": self.cost(main, b),
		                                    "for_others": self.cost(b)})
		# nothing keeps it: not the no-show's hold of a paid stay, nor the desk's notice
		self.assertFalse(_paid_in_full(frappe.get_doc("Reservation", b)))
		self.assertEqual(frappe.db.get_value("Reservation", b, "status"), "Pending Payment")
		detail = api.reservation_detail(b)
		self.assertEqual((detail["money"]["paid"], detail["paid_on_bills"], detail["group_paid"]), (0.0, 0.0, 0.0))

	def test_the_group_s_bill_paid_all(self):
		main, b = self.group(master_index=0, master_pays="Room only")
		api.add_folio_payment(self.bill, "Card", self.cost(main, b), kind="Advance")
		for x in (main, b):
			self.assertEqual(self.money(x), {"paid": self.cost(x), "covered": 0.0, "due": 0.0, "for_others": 0.0})
		self.assertTrue(_paid_in_full(frappe.get_doc("Reservation", b)))

	def test_the_group_s_bill_paid_one_room(self):
		main, b = self.group(master_index=0, master_pays="Room only")
		api.add_folio_payment(self.bill, "Card", self.cost(b), kind="Advance")
		# the others first, as due asks the main room for what lacks
		self.assertEqual(self.money(b), {"paid": self.cost(b), "covered": 0.0, "due": 0.0, "for_others": 0.0})
		self.assertEqual(self.money(main), {"paid": 0.0, "covered": 0.0, "due": self.cost(main), "for_others": 0.0})

	def test_a_price_box_says_paid_what_the_page_says_of_each_room(self):  # 84C
		from kamra.party_change import party_preview
		main, b = self.group(master_index=0, master_pays="Room only")
		both = self.cost(main, b)
		api.add_folio_payment(open_folio(frappe.get_doc("Reservation", main)), "Cash", both, kind="Advance")
		for x in (main, b):
			seen, page = party_preview(x, 2), self.money(x)
			self.assertEqual((seen["paid"], seen["new_balance"]), (page["paid"], page["due"]))
		api.add_folio_payment(open_folio(frappe.get_doc("Reservation", main)), "Cash", 300, kind="Advance")
		seen = party_preview(main, 2)  # something goes back: all that room paid, and what is over
		self.assertEqual((seen["paid"], seen["new_balance"]), (both + 300, -300))
		self.assertEqual(party_preview(b, 2)["paid"], self.cost(b))

	def test_a_room_paid_itself(self):
		main, b = self.group(master_index=0, master_pays="Room only")
		api.add_folio_payment(open_folio(frappe.get_doc("Reservation", b)), "Cash", self.cost(b), kind="Advance")
		self.assertEqual(self.money(b), {"paid": self.cost(b), "covered": 0.0, "due": 0.0, "for_others": 0.0})
		self.assertEqual(self.money(main), {"paid": 0.0, "covered": 0.0, "due": self.cost(main), "for_others": 0.0})

	def test_the_main_room_paid_all_on_its_own_bill(self):
		main, b = self.group(master_index=0, master_pays="Room only")
		api.add_folio_payment(open_folio(frappe.get_doc("Reservation", main)), "Cash", self.cost(main, b), kind="Advance")
		for x in (main, b):
			self.assertEqual(self.money(x), {"paid": self.cost(x), "covered": 0.0, "due": 0.0, "for_others": 0.0})
		# that money waits on the main room's bill: it does not keep the other's hold
		if frappe.db.get_value("Reservation", b, "status") in ("Pending Payment", "Held"):
			self.assertEqual(api.reservation_detail(b)["paid_on_bills"], 0.0)

	def test_a_company_on_credit(self):
		corp = _corp("UT Paid Shown Corp", 1, rules=("Room",))
		stays = self.group(company=corp)
		for x in stays:
			self.assertEqual(self.money(x), {"paid": 0.0, "covered": self.cost(x), "due": 0.0, "for_others": 0.0})
			self.assertEqual(api._stay_balance(x)["covered_by"], {"company": corp})

	def test_half_paid_is_not_paid_in_full(self):
		main, b = self.group(master_index=0, master_pays="Room only")
		half = round(self.cost(b) / 2, 2)
		api.add_folio_payment(self.bill, "Card", half, kind="Advance")
		self.assertEqual(self.money(b), {"paid": half, "covered": round(self.cost(b) - half, 2), "due": 0.0, "for_others": 0.0})
		# not held as a paid stay at its no-show, no payment confirmation, no "Paid" on the board
		self.assertFalse(_paid_in_full(frappe.get_doc("Reservation", b)))
		frappe.db.set_value("Reservation", b, "status", "Confirmed")
		self.assertEqual(payment_receipt.payment_receipt_recipient(b)["reason"], "Available once the booking is paid in full.")
		row = next(r for r in api.front_desk_snapshot(PROP, d(0))["arrivals"] if r.name == b)
		self.assertEqual((row["paid_total"], row["balance_due"], row["covered"]), (half, 0.0, round(self.cost(b) - half, 2)))
		# nor once in house with its own extras paid, while the group owes
		self.stay(main, b)
		laundry = api.post_stay_charge(b, "Laundry", "UT washed", 50)["folio"]
		api.add_folio_payment(laundry, "Cash", flt(frappe.db.get_value("Folio", laundry, "balance")))
		row = next(r for r in api.front_desk_snapshot(PROP, d(0))["in_house"] if r.name == b)
		self.assertEqual((row["balance_due"], row["group_owes"]), (0.0, round(self.cost(main, b) - half, 2)))
		self.assertEqual(payment_receipt.payment_receipt_recipient(b)["reason"], "Available once the booking is paid in full.")

	def test_an_extra_paid_on_a_bill_already_closed(self):
		for first in (0, 1):  # the main room's, then the other's
			with self.subTest(room=first):
				frappe.db.savepoint("ut_closed_bill")
				stays = self.group(master_index=0, master_pays="Room only")
				main, b = stays
				x = stays[first]
				bill = open_folio(frappe.get_doc("Reservation", x))
				api.add_folio_charge(bill, "Laundry", "UT extra", 100)
				total = flt(frappe.db.get_value("Folio", bill, "grand_total"))
				api.add_folio_payment(bill, "Cash", total, kind="Payment")
				before = self.money(main), self.money(b)
				self.assertEqual(self.money(x)["paid"], total)
				frappe.db.set_value("Folio", bill, "status", "Closed")
				self.assertEqual((self.money(main), self.money(b)), before)
				frappe.db.rollback(save_point="ut_closed_bill")
				frappe.local.document_cache = {}

	def test_a_cent_of_rounding_is_nobody_s(self):
		main, b = self.group(master_index=0, master_pays="Room only")
		api.add_folio_payment(self.bill, "Card", self.cost(main, b), kind="Advance")
		# the nights, each rounded, came to a cent less than the booking's total
		split = Position.paid_split
		with patch.object(Position, "paid_split", lambda p: {n: round(x - 0.01, 2) for n, x in split(p).items()}):
			for x in (main, b):
				self.assertEqual(self.money(x), {"paid": self.cost(x), "covered": 0.0, "due": 0.0, "for_others": 0.0})
				self.assertNotIn("covered_by", api._stay_balance(x))

	def stay(self, *names):
		for n, name in enumerate(names):
			api.confirm_pending_reservation(name) if frappe.db.get_value("Reservation", name, "status") != "Confirmed" else None
			api.check_in(name, room=self.rooms[n])
		for day in (0, 1):
			for name in names:
				post_room_night(frappe.get_doc("Reservation", name), d(day))

	def expected(self):
		"""What the forecast expects of the group's rooms."""
		return round(sum(x["amount"] for day in books.cash_forecast(PROP, opening=0)["days"] for x in day["items"]
		                 if x["kind"] in ("departures", "deposits")), 2)

	def test_the_forecast_does_not_expect_a_paid_group_again(self):
		stays = self.group(master_index=0, master_pays="Room only")
		cost = self.cost(*stays)
		self.assertEqual(self.expected(), cost)  # to come, nobody paid: once
		api.add_folio_payment(self.bill, "Card", cost - 500, kind="Advance")
		self.assertEqual(self.expected(), 500.0)
		for n, name in enumerate(stays):
			if frappe.db.get_value("Reservation", name, "status") != "Confirmed":
				api.confirm_pending_reservation(name)
			api.check_in(name, room=self.rooms[n])
			self.assertEqual(self.expected(), 500.0, n)  # one in house, then the two
		api.add_folio_payment(self.bill, "Card", 500)
		self.assertEqual(self.expected(), 0.0)

	def test_a_company_on_credit_that_does_not_pay_the_rooms(self):
		corp = _corp("UT Paid Shown Laundry Corp", 1, rules=("Laundry",))
		main, b = self.group(company=corp, master_index=0, master_pays="Room only")
		cost = self.cost(main, b)
		self.assertEqual(self.money(main), {"paid": 0.0, "covered": 0.0, "due": cost, "for_others": self.cost(b)})
		self.assertEqual(api._stay_balance(b)["covered_by"], {"reservation": main})
		self.assertEqual(self.expected(), cost)
		self.stay(main, b)
		# what its rules do say goes on the group's bill, and is the company's
		laundry = api.post_stay_charge(b, "Laundry", "UT washed", 100)
		self.assertEqual(frappe.db.get_value("Folio", laundry["folio"], "folio_type"), "Group", laundry)
		extra = round(flt(frappe.db.get_value("Folio", self.bill, "balance")) - cost, 2)
		self.assertGreater(extra, 0)
		self.at(d(2), "kamra.folio", "kamra.business_date", "kamra.ledger", "kamra.checkin", "kamra.checkout", "kamra.api")
		self.assertEqual(checkout.checkout_context(main)["collect"], [])
		api.check_out(main)
		# the last to leave is asked for the rooms, not for the company's part
		self.assertEqual(flt(api._stay_balance(b)["due"]), cost)
		ctx = checkout.checkout_context(b)
		self.assertEqual([(c["folio"], c["amount"]) for c in ctx["collect"]], [(self.bill, cost)])
		with self.assertRaises(frappe.ValidationError):
			api.check_out(b)
		api.add_folio_payment(self.bill, "Cash", cost)
		api.check_out(b)
		self.assertEqual(frappe.get_all("City Ledger Entry", filters={"folio": self.bill}, pluck="debit"), [extra])

	def last_day(self, n=2):
		self.at(d(n), "kamra.folio", "kamra.business_date", "kamra.ledger", "kamra.checkin", "kamra.checkout", "kamra.api", "kamra.books")

	def leave(self, name):
		"""Check-out as the desk does it: what the booking's page asks for, paid, and out. What it paid."""
		ctx = checkout.checkout_context(name)
		asked = round(sum(c["amount"] for c in ctx["collect"]), 2)
		self.assertEqual((flt(api._stay_balance(name)["due"]), ctx["refunds"]), (asked, []))
		for c in ctx["collect"]:
			api.add_folio_payment(c["folio"], "Cash", c["amount"])
		api.check_out(name)
		return asked

	def billed(self, bill=None):
		"""What the company was billed for."""
		return round(sum(flt(x.debit) - flt(x.credit) for x in frappe.get_all(
			"City Ledger Entry", filters={"folio": bill or self.bill}, fields=["debit", "credit"])), 2)

	def test_the_company_s_part_is_billed_once(self):
		corp = _corp("UT Paid Shown Laundry Corp", 1, rules=("Laundry",))
		main, b = self.group(company=corp, master_index=0, master_pays="Room only")
		self.stay(main, b)
		api.post_stay_charge(b, "Laundry", "UT washed", 100)
		cost = self.cost(main, b)
		extra = round(flt(frappe.db.get_value("Folio", self.bill, "balance")) - cost, 2)
		self.last_day()
		self.assertEqual((self.leave(main), self.leave(b)), (0.0, cost))
		self.assertEqual(self.billed(), extra)
		# the last to leave comes back for one night more: that is all there is to pay
		api.reinstate_checkout(b, "UT one night more")
		api.amend_stay(b, d(0), d(3), confirm_price=1)
		post_room_night(frappe.get_doc("Reservation", b), d(2))
		self.last_day(3)
		self.assertEqual(self.leave(b), round(self.cost(main, b) - cost, 2))
		self.assertEqual(self.billed(), extra)
		self.assertEqual(flt(frappe.db.get_value("Folio", self.bill, "balance")), 0.0)

	def test_settling_the_bill_asks_the_guests_for_their_part(self):
		corp = _corp("UT Paid Shown Laundry Corp", 1, rules=("Laundry",))
		main, b = self.group(company=corp, master_index=0, master_pays="Room only")
		self.stay(main, b)
		api.post_stay_charge(b, "Laundry", "UT washed", 100)
		cost, balance = self.cost(main, b), flt(frappe.db.get_value("Folio", self.bill, "balance"))
		extra = round(balance - cost, 2)
		self.assertEqual(api.group_detail(self.g)["master_folio_company_part"], extra)
		with self.assertRaisesRegex(frappe.ValidationError, "Collect the other"):
			api.settle_group_bill(self.g, to_city_ledger=1)
		self.assertEqual(self.billed(), 0.0)
		out = api.settle_group_bill(self.g, mode="Cash")  # no amount: the guests' part
		self.assertEqual((out["balance"], out["closed"]), (extra, False))
		self.assertTrue(api.settle_group_bill(self.g, to_city_ledger=1)["closed"])
		self.assertEqual(self.billed(), extra)

	def test_no_advance_is_asked_that_is_not_owed(self):
		a, b = self.group(nights=1)
		cost = self.cost(a, b)
		api.add_folio_payment(self.bill, "Card", cost - 500, kind="Advance")
		owes = {x: self.money(x)["due"] for x in (a, b)}
		self.assertEqual(sorted(owes.values()), [0.0, 500.0])  # the group's money pays one of them in full
		asked = {x: flt(deposit_state(frappe.get_doc("Reservation", x))["due"]) for x in (a, b)}
		self.assertEqual(asked, owes)
		self.assertEqual(self.expected(), 500.0)

	def test_no_advance_is_asked_again_with_a_main_room(self):
		main, b = self.group(nights=1, master_index=0, master_pays="Room only")
		api.add_folio_payment(self.bill, "Card", self.cost(main, b) - 500, kind="Advance")  # the other's is paid
		self.assertEqual([flt(deposit_state(frappe.get_doc("Reservation", x))["due"]) for x in (main, b)], [500.0, 0.0])

	def test_the_main_room_s_extras_are_not_the_company_s(self):
		corp = _corp("UT Paid Shown Corp", 1, rules=("Room",))
		main, b = self.group(company=corp, master_index=0, master_pays="Everything except liquor")
		self.assertEqual(self.expected(), 0.0)
		self.stay(main, b)
		api.post_stay_charge(b, "Laundry", "UT washed", 100)
		api.post_stay_charge(b, "Food & Beverage", "UT dinner", 52.5)  # its tax leaves half a cent
		cost = self.cost(main, b)
		extras = round(flt(frappe.db.get_value("Folio", self.bill, "balance")) - cost, 2)
		self.assertEqual(self.expected(), extras)  # the company's part is not cash of these days
		self.last_day()
		self.assertEqual((self.leave(main), self.leave(b)), (0.0, extras))
		self.assertAlmostEqual(self.billed(), cost, delta=0.011)
		self.assertEqual(flt(frappe.db.get_value("Folio", self.bill, "balance")), 0.0)

	def test_a_company_without_credit_is_billed_nothing(self):
		corp = _corp("UT Paid Shown Plain Corp", 0, rules=("Room",))
		x = make_reservation(PROP, self.rt, d(0), d(2), company=corp).name
		self.stay(x)
		laundry = api.post_stay_charge(x, "Laundry", "UT washed", 100)["folio"]
		total = round(self.cost(x) + flt(frappe.db.get_value("Folio", laundry, "balance")), 2)
		self.last_day()
		self.assertEqual(self.leave(x), total)
		self.assertEqual(self.money(x)["paid"], total)

	def test_the_company_s_account_never_takes_the_guests_part(self):
		"""By the folio's own transfer (ledger.city_ledger_transfer), as by «Settle the group's bill»."""
		corp = _corp("UT Paid Shown Laundry Corp", 1, rules=("Laundry",))
		main, b = self.group(company=corp, master_index=0, master_pays="Room only")
		self.stay(main, b)
		api.post_stay_charge(b, "Laundry", "UT washed", 100)
		cost = self.cost(main, b)
		extra = round(flt(frappe.db.get_value("Folio", self.bill, "balance")) - cost, 2)
		other = _corp("UT Paid Shown Corp", 1, rules=("Room",))
		for company in (None, corp, other):
			with self.subTest(company=company), self.assertRaisesRegex(frappe.ValidationError, "Collect the other"):
				ledger.city_ledger_transfer(self.bill, company)
		self.assertEqual(self.billed(), 0.0)
		api.add_folio_payment(self.bill, "Cash", cost)
		self.assertEqual(ledger.city_ledger_transfer(self.bill)["amount"], extra)
		self.assertEqual(self.billed(), extra)

	def test_no_advance_is_asked_of_what_the_stay_s_company_pays(self):
		meal = frappe.get_doc({"doctype": "Meal Plan", "property": PROP, "code": "CP", "label": "UT Breakfast",
		                       "price_per_adult": 100, "price_per_child": 0}).insert(ignore_permissions=True).name
		book = lambda **kw: make_reservation(PROP, self.rt, d(0), d(2), meal_plan=meal, **kw).name
		asks = lambda x: flt(deposit_state(frappe.get_doc("Reservation", x))["due"])
		plain = book()
		usual = asks(plain)  # one night, with its meals
		meals = round(self.cost(plain) - self.cost(make_reservation(PROP, self.rt, d(5), d(7)).name), 2)
		self.assertGreater(meals, 0)
		self.assertEqual((usual, self.expected()), (self.cost(plain) / 2, self.cost(plain)))
		api.cancel_reservation(plain, "UT")
		# no credit, or a company that does not pay the stay: its guest is asked as ever
		for credit, rules in ((0, ("Room",)), (1, ("Laundry",))):
			with self.subTest(credit=credit, rules=rules):
				x = book(company=_corp("UT Paid Shown One Corp", credit, rules=rules))
				self.assertEqual((asks(x), self.expected()), (usual, self.cost(x)))
				api.cancel_reservation(x, "UT")
		# it pays all of it: nothing; only the room: the meals
		for rules, part in (((), 0.0), (("Room",), meals)):
			with self.subTest(rules=rules):
				x = book(company=_corp("UT Paid Shown One Corp", 1, rules=rules))
				self.assertEqual((asks(x), self.expected()), (part, part))
				if part:  # paid, it is not asked again
					api.record_advance(x, part, "Cash")
					self.assertEqual((asks(x), self.expected()), (0.0, 0.0))
				api.cancel_reservation(x, "UT")

	def with_meals(self, rules):
		"""(a room of two nights with meals, of a company on credit; what its meals cost)."""
		meal = frappe.db.exists("Meal Plan", {"property": PROP}) or frappe.get_doc({
			"doctype": "Meal Plan", "property": PROP, "code": "CP", "label": "UT Breakfast", "price_per_adult": 100,
			"price_per_child": 0}).insert(ignore_permissions=True).name
		corp = _corp("UT Paid Shown One Corp", 1, rules=rules)
		x = make_reservation(PROP, self.rt, d(0), d(2), meal_plan=meal, company=corp).name
		return x, round(self.cost(x) - self.cost(make_reservation(PROP, self.rt, d(5), d(7)).name), 2)

	def test_what_the_stay_s_company_takes_on_credit_is_not_its_guest_s_to_pay(self):  # HR-497
		for rules in ((), ("Room",)):
			with self.subTest(rules=rules):
				frappe.db.savepoint("ut_hr497")
				x, meals = self.with_meals(rules)
				cost, mine = self.cost(x), meals if rules else 0.0
				covered = round(cost - mine, 2)
				self.assertEqual(self.money(x), {"paid": 0.0, "covered": covered, "due": mine, "for_others": 0.0})
				self.assertEqual(api._stay_balance(x)["covered_by"], {"company": "UT Paid Shown One Corp"})
				self.assertEqual(checkin.checkin_flow(x)["billing"]["balance_due"], mine)
				# a link asks the guest for no more than their part
				self.assertRaises(frappe.ValidationError, api.deposit_payment_link, x, mine + 1)
				if mine:
					api.record_advance(x, mine, "Cash")
				self.assertEqual(self.money(x), {"paid": mine, "covered": covered, "due": 0.0, "for_others": 0.0})
				# nothing is left to ask, and it is not paid: nothing says so, nor holds it as paid
				res = frappe.get_doc("Reservation", x)
				self.assertFalse(_paid_in_full(res))
				self.assertIsNotNone(payment_receipt.payment_receipt_recipient(x)["reason"])
				res.ota_collect = "Hotel"
				self.assertEqual(channel_payments.collection(res, api._stay_balance(x))["state"], "settled")
				# as check-out asks for it, and in house it still says what the company takes (45j)
				api.check_in(x, room=self.rooms[0])
				self.assertEqual((self.money(x)["due"], self.money(x)["covered"]), (0.0, covered))
				self.last_day()
				self.assertEqual(self.leave(x), 0.0)
				frappe.db.rollback(save_point="ut_hr497")
				frappe.local.document_cache = {}
				self.at(d(0), *MODULES, "kamra.checkout")

	def test_the_forecast_leaves_out_the_meals_the_stay_s_company_pays(self):  # HR-497
		x, meals = self.with_meals(("Meal Plan",))
		self.assertGreater(meals, 0)
		self.assertEqual(self.expected(), round(self.cost(x) - meals, 2))

	def test_the_nights_one_by_one_or_all_at_once_ask_the_same(self):  # HR-498
		# the company pays the room: the guest's money pays first what is the guest's, the rest the room
		for group in (False, True):
			for pays, minibar in (("meals", 0), ("all", 0), ("all", 50)):
				asked = []
				for one_by_one in (True, False):
					frappe.db.savepoint("ut_hr498")
					x, meals = self.with_meals(("Room",))
					if group:
						g = frappe.get_doc({"doctype": "Group Booking", "property": PROP, "group_name": "UT HR498",
						                    "status": "Confirmed", "company": "UT Paid Shown One Corp"})
						g.insert(ignore_permissions=True, ignore_mandatory=True)
						frappe.db.set_value("Reservation", x, "group_booking", g.name)
					room = round(self.cost(x) - meals, 2)
					api.record_advance(x, meals if pays == "meals" else self.cost(x), "Cash")
					api.check_in(x, room=self.rooms[0])
					for n in (0, 1) if one_by_one else ():
						post_room_night(frappe.get_doc("Reservation", x), d(n))
					self.last_day()
					if minibar:
						api.post_stay_charge(x, "Minibar", "UT water", minibar)
					asked.append((self.leave(x), round(sum(flt(e.debit) - flt(e.credit) for e in frappe.get_all(
						"City Ledger Entry", filters={"property": PROP}, fields=["debit", "credit"])), 2)))
					frappe.db.rollback(save_point="ut_hr498")
					frappe.local.document_cache = {}
					self.at(d(0), *MODULES, "kamra.checkout")
				with self.subTest(group=group, pays=pays, minibar=minibar):
					self.assertEqual(asked[0], asked[1])
					self.assertEqual(asked[0][0], 0.0)
					if not minibar:
						self.assertEqual(asked[0][1], room if pays == "meals" else 0.0)

	def test_a_night_voided_on_the_company_s_bill_gives_its_guest_their_money_back(self):  # HR-498
		x, meals = self.with_meals(("Room",))
		api.record_advance(x, self.cost(x), "Cash")
		api.check_in(x, room=self.rooms[0])
		post_room_night(frappe.get_doc("Reservation", x), d(0))
		guest, company = (frappe.db.get_value("Folio", {"reservation": x, "folio_type": t}) for t in ("Guest", "Company"))

		def held():
			return [round(flt(frappe.db.get_value("Folio", f, "balance")), 2) for f in (guest, company)]

		room = round((self.cost(x) - meals) / 2, 2)
		self.assertEqual(held(), [round(-room - meals / 2, 2), 0.0])
		night = next(c.name for c in frappe.get_doc("Folio", company).charges if c.charge_type == "Room")
		api.void_folio_charge(company, night, "UT wrong night")
		self.assertEqual(held(), [round(-2 * room - meals / 2, 2), 0.0])
		api.refund_folio_payment(guest, 2 * room, "Cash", "UT they leave")  # more than their own bill had before

	def test_the_forecast_in_house_leaves_out_the_meals_the_company_pays(self):  # HR-498
		x, meals = self.with_meals(("Meal Plan",))
		api.check_in(x, room=self.rooms[0])
		self.assertEqual(self.expected(), round(self.cost(x) - meals, 2))

	def test_a_new_price_says_what_the_booking_will(self):  # HR-498
		x, meals = self.with_meals(("Room",))
		api.record_advance(x, 100, "Cash")
		total = self.cost(x) + 300
		nights = [{"date": d(0), "price": 1200}]
		shown = [api.stay_prices_preview(x, nights)["new_balance"], api.stay_total_preview(x, total)["new_balance"]]
		self.assertEqual(shown, [round(meals - 100, 2)] * 2)
		api.set_stay_total(x, total, seen_total=self.cost(x))
		self.assertEqual(self.money(x)["due"], shown[1])

	def test_what_a_company_without_credit_is_charged_before_arrival_is_owed(self):
		corp = _corp("UT Paid Shown Plain Corp", 0, rules=("Laundry",))
		x = make_reservation(PROP, self.rt, d(0), d(1), company=corp).name
		folio = api.post_stay_charge(x, "Laundry", "UT washed", 200)["folio"]
		self.assertEqual(frappe.db.get_value("Folio", folio, "folio_type"), "Company")
		extra, cost = flt(frappe.db.get_value("Folio", folio, "balance")), self.cost(x)
		api.add_folio_payment(folio, "Cash", extra)
		api.record_advance(x, cost - 200, "Cash")
		self.assertEqual((self.money(x)["paid"], self.money(x)["due"]), (round(cost - 200 + extra, 2), 200.0))
		self.assertEqual(payment_receipt.payment_receipt_recipient(x)["reason"], "Available once the booking is paid in full.")
		api.record_advance(x, 200, "Cash")
		self.assertEqual(self.money(x)["due"], 0.0)

	def test_the_last_room_with_something_on_the_group_s_bill_settles_it(self):  # HR-499
		# `a` leaves after a night, `b` after two; whoever the bill hangs from, nothing is left on it
		x, meals = self.with_meals(())
		one, room, meal = meals / 2, (self.cost(x) - meals) / 2, frappe.db.get_value("Reservation", x, "meal_plan")  # of a night
		api.cancel_reservation(x, "UT")
		credit, plain = (_corp(f"UT Paid Shown Group {c}", c, rules=("Meal Plan",)) for c in (1, 0))
		washes = _corp("UT Paid Shown Washes", 0, rules=("Laundry",))
		own = _corp("UT Paid Shown One Corp", 1, rules=("Room",))
		# (the group's company, what each room has, paid on the bill, laundry of `b`): asked of `a`, of `b`, to that company
		for case, company, a_is, b_is, on_bill, laundry, want in (
				("the company pays the meals", credit, {}, {}, 0, 0, (room, 2 * room, 3 * one)),
				("the same, without credit", plain, {}, {}, 0, 0, (room, 2 * room + 3 * one, 0.0)),
				("the money of the bill pays the meals and one room", None, {}, {"company": own}, 500, 0, (0.0, 500.0 + 3 * one, 0.0)),
				("an extra, with the nights paid elsewhere", washes, {}, {"meal_plan": None}, 0, 100, (room + one, None, 0.0)),
				("money on the bill of nobody", None, {"pays_own_charges": 1}, {"pays_own_charges": 1}, 300, 0,
				 (room + one, 2 * room + 2 * one - 300, 0.0))):
			told = []
			for one_by_one in (True, False):
				frappe.db.savepoint("ut_hr499")
				a, b = (make_reservation(PROP, self.rt, d(0), d(n), **{"meal_plan": meal, **kw}).name
				        for n, kw in ((1, a_is), (2, b_is)))
				g = frappe.get_doc({"doctype": "Group Booking", "property": PROP, "group_name": "UT HR499",
				                    "status": "Confirmed", "company": company})
				g.insert(ignore_permissions=True, ignore_mandatory=True)
				for x in (a, b):
					frappe.db.set_value("Reservation", x, "group_booking", g.name)
				if on_bill:
					api.add_folio_payment(api.group_master_folio(g.name)["folio"], "Cash", on_bill, kind="Advance")
				before = round(sum(flt(api._stay_balance(x)["due"]) for x in (a, b)), 2)
				for x, number in zip((a, b), self.rooms):
					api.check_in(x, room=number)
					if one_by_one:
						post_room_night(frappe.get_doc("Reservation", x), d(0))
				asked = []
				for n, x in ((1, a), (2, b)):
					self.last_day(n)
					if laundry and x == b:
						api.post_stay_charge(b, "Laundry", "UT washed", laundry)
					ctx = checkout.checkout_context(x)
					asked.append(round(sum(c["amount"] for c in ctx["collect"]) - sum(r["amount"] for r in ctx["refunds"]), 2))
					self.assertAlmostEqual(flt(api._stay_balance(x)["due"]), asked[-1], 2)
					if ctx["collect"] or ctx["refunds"]:  # as the desk's check-out does before it takes the money
						post_remaining_nights(frappe.get_doc("Reservation", x))
					for c in ctx["collect"]:
						api.add_folio_payment(c["folio"], "Cash", c["amount"])
					for r in ctx["refunds"]:
						api.refund_folio_payment(r["folio"], r["amount"], r["mode"], "UT")
					api.check_out(x)
					if one_by_one and x == a:
						post_room_night(frappe.get_doc("Reservation", b), d(1))
				left = [f for f in frappe.get_all("Folio", or_filters={"reservation": ("in", (a, b)), "group_booking": g.name},
				                                  fields=["name", "balance"]) if abs(flt(f.balance)) > 0.009]
				if not laundry and not a_is:  # nothing new since: their pages said it before they came
					self.assertAlmostEqual(before, sum(asked), 2, msg=case)
				told.append((*asked, round(sum(flt(e.debit) - flt(e.credit) for e in frappe.get_all("City Ledger Entry", filters={
					"property": PROP, "account": ("in", frappe.get_all("City Ledger Account", filters={
						"company": company or "-"}, pluck="name") or [""])}, fields=["debit", "credit"])), 2), left))
				frappe.db.rollback(save_point="ut_hr499")
				frappe.local.document_cache = {}
				self.at(d(0), *MODULES, "kamra.checkout")
			with self.subTest(case):
				self.assertEqual(told[0], told[1])
				self.assertEqual(told[0][3], [])
				for got, exp in zip(told[0], want):
					if exp is not None:
						self.assertAlmostEqual(got, exp, 2)

	def test_the_bill_of_a_group_a_platform_collects_is_settled_too(self):  # HR-499
		# its nights are on no bill of the group: an extra the main room pays, or money put there, are
		for what, first, want in (("extra", "a", {"a": 100.0}), ("extra", "b", {"a": 100.0}), ("late", "a", {"b": 100.0}),
		                          ("money", "a", {"a": -330.0}), ("money", "b", {"a": -330.0})):
			with self.subTest(what=what, first=first):
				frappe.db.savepoint("ut_hr499")
				stays = {k: make_reservation(PROP, self.rt, d(0), d(1), source="OTA", channel="Airbnb", ota_ref=f"UT499{k}",
				                             ota_collect="OTA").name for k in "ab"}
				g = frappe.get_doc({"doctype": "Group Booking", "property": PROP, "group_name": "UT HR499", "status": "Confirmed",
				                    "master_reservation": stays["a"], "master_pays": "Everything except liquor"})
				g.insert(ignore_permissions=True, ignore_mandatory=True)
				for x in stays.values():
					frappe.db.set_value("Reservation", x, "group_booking", g.name)
				if what == "money":
					api.add_folio_payment(api.group_master_folio(g.name)["folio"], "Cash", 330, kind="Advance")
				for x, number in zip(stays.values(), self.rooms):
					api.check_in(x, room=number)
				if what == "extra":
					api.post_stay_charge(stays["b"], "Laundry", "UT washed", 100)
				self.last_day(1)
				asked = {}
				for k in sorted(stays, key=lambda k: k != first):
					if what == "late" and k == "b":  # the main room is gone: it is its own
						api.post_stay_charge(stays["b"], "Laundry", "UT washed", 100)
					ctx = checkout.checkout_context(stays[k])
					due = round(sum(c["amount"] for c in ctx["collect"]) - sum(r["amount"] for r in ctx["refunds"]), 2)
					self.assertAlmostEqual(flt(api._stay_balance(stays[k])["due"]), due, 2)
					if due:
						asked[k] = due
						post_remaining_nights(frappe.get_doc("Reservation", stays[k]))
					for c in ctx["collect"]:
						api.add_folio_payment(c["folio"], "Cash", c["amount"])
					for r in ctx["refunds"]:
						api.refund_folio_payment(r["folio"], r["amount"], r["mode"], "UT")
					api.check_out(stays[k])
				left = [f.balance for f in frappe.get_all("Folio", filters={"group_booking": g.name}, fields=["balance"]) if abs(flt(f.balance)) > 0.009]
				self.assertEqual((asked, left), (want, []))
				frappe.db.rollback(save_point="ut_hr499")
				frappe.local.document_cache = {}
				self.at(d(0), *MODULES, "kamra.checkout")

	def test_the_last_room_s_link_pays_what_the_check_out_would_ask(self):  # HR-501
		from kamra import payments
		frappe.get_doc({"doctype": "Payment Gateway Settings", "property": PROP, "gateway": "Razorpay", "enabled": 1,
		                "test_mode": 1}).insert(ignore_permissions=True)
		a, b = self.group()
		for x in (a, b):
			frappe.db.set_value("Reservation", x, "status", "Confirmed")
		api.add_folio_payment(self.bill, "Cash", 50, kind="Advance")
		for x, number in zip((a, b), self.rooms):
			api.check_in(x, room=number)
		api.post_stay_charge(b, "Laundry", "UT washed", 100)
		own = api.stay_due(b)
		self.assertLess(own, 200)  # two rooms in house: the group's part is asked of neither
		self.assertEqual(api.stay_due(a), 0)
		self.last_day(2)
		api.check_out(a)
		due = round(flt(api._stay_balance(b)["due"]), 2)
		self.assertAlmostEqual(due, own + self.cost(a, b) - 50, 2)
		account, folio = api.stay_account(b), open_folio(frappe.get_doc("Reservation", b))
		self.assertEqual((account["due"], account.get("own")), (due, own))
		self.assertRaises(frappe.ValidationError, api.folio_payment_link, folio, due + 1)

		# the desk takes part of it on the group's bill: the link asks too much now; one for its own bill stands
		for amount, left in ((due, "Annulled"), (own, "Open")):
			frappe.db.savepoint("ut_hr501")
			link = api.folio_payment_link(folio, amount=amount)["link_id"]
			api.add_folio_payment(self.bill, "Cash", 500)
			payments.close_group_links(self.g)
			self.assertEqual(frappe.db.get_value(payments.RECORD, {"link_id": link}, "state"), left)
			frappe.db.rollback(save_point="ut_hr501")
			frappe.local.document_cache = {}

		link = api.folio_payment_link(folio, amount=due)
		payments.settle_payment_link(folio, link["link_id"], due, reference="pay_hr501")
		self.assertEqual(api.stay_due(b), 0)
		ctx = checkout.checkout_context(b)
		self.assertEqual((ctx["collect"], ctx["refunds"]), ([], []))
		api.check_out(b)
		self.assertEqual([f.balance for f in frappe.get_all("Folio", or_filters={
			"reservation": ("in", (a, b)), "group_booking": self.g}, fields=["balance"]) if abs(flt(f.balance)) > 0.009], [])

	def test_the_group_s_job_that_the_database_drops_is_made_again(self):
		from kamra import localization, payments
		from kamra.tests.test_job_goes_again import queue_runs
		frappe.get_doc({"doctype": "Payment Gateway Settings", "property": PROP, "gateway": "Razorpay", "enabled": 1,
		                "test_mode": 1}).insert(ignore_permissions=True)
		a, b = self.group()
		for x, number in zip((a, b), self.rooms):
			frappe.db.set_value("Reservation", x, "status", "Confirmed")
			api.check_in(x, room=number)
			api.post_stay_charge(x, "Laundry", "UT washed", 100)
		links = [api.folio_payment_link(open_folio(frappe.get_doc("Reservation", x)), amount=api.stay_due(x))["link_id"]
		         for x in (a, b)]
		frappe.db.set_value("Payment Gateway Settings", {"property": PROP}, "test_mode", 0)
		frappe.clear_document_cache("Payment Gateway Settings")
		with patch.object(api, "stay_due", return_value=1.0), \
				patch.object(localization, "cancel_gateway_link", return_value={}):
			self.assertEqual(queue_runs("kamra.payments.close_group_links", "kamra.realtime.notify", group=self.g), links)
		for x, link in zip((a, b), links):
			self.assertEqual(frappe.db.get_value(payments.RECORD, {"link_id": link}, "state"), "Annulled")
			self.assertEqual(frappe.db.count("Comment", {"reference_name": x, "content": ("like", "Payment link of%annulled.")}), 1)

	def test_what_the_last_room_paid_in_part_is_all_told(self):  # HR-513c
		from kamra import payments
		from kamra.folio import paid_for_group
		frappe.get_doc({"doctype": "Payment Gateway Settings", "property": PROP, "gateway": "Razorpay", "enabled": 1,
		                "test_mode": 1}).insert(ignore_permissions=True)
		a, b = self.group()
		for x in (a, b):
			frappe.db.set_value("Reservation", x, "status", "Confirmed")
		api.add_folio_payment(self.bill, "Cash", 50, kind="Advance")  # the group's bill pays the rooms
		for x, number in zip((a, b), self.rooms):
			api.check_in(x, room=number)
		api.post_stay_charge(b, "Laundry", "UT washed", 100)
		self.last_day(2)
		api.check_out(a)
		folio, total = open_folio(frappe.get_doc("Reservation", b)), api.stay_due(b)

		def told():
			account = api.stay_account(b)
			theirs = paid_for_group(b, account["paid"])
			return [round(x, 2) for x in (account["total"] + theirs, account["paid"] + theirs, account["due"])]

		self.assertEqual(told(), [total, 0.0, total])
		for amount, paid in ((60, 60), (940, 1000), (total - 1000, total)):  # less than its own bill, more, and the rest
			link = api.folio_payment_link(folio, amount=amount)
			payments.settle_payment_link(folio, link["link_id"], amount, mode="Card", reference=f"ut513c{paid}")
			self.assertEqual(told(), [total, paid, round(total - paid, 2)])
		api.check_out(b)
		self.assertEqual(told(), [total, total, 0.0])

	def test_a_fee_settled_on_its_own_room_s_bill_looks_at_the_last_room_s_link(self):  # HR-501
		from kamra import payments
		frappe.get_doc({"doctype": "Payment Gateway Settings", "property": PROP, "gateway": "Razorpay", "enabled": 1,
		                "test_mode": 1}).insert(ignore_permissions=True)
		a, b = self.group()
		for x in (a, b):
			frappe.db.set_value("Reservation", x, "status", "Confirmed")
		api.add_folio_payment(self.bill, "Cash", 50, kind="Advance")
		api.check_in(b, room=self.rooms[1])
		api.cancel_reservation(a)
		api.post_stay_charge(b, "Laundry", "UT washed", 100)
		fee = frappe.get_doc("Folio", {"reservation": a, "folio_type": "Guest"})
		account, folio = api.stay_account(b), open_folio(frappe.get_doc("Reservation", b))
		self.assertGreater(fee.balance, 0)
		self.assertAlmostEqual(account["due"], account["own"] + self.cost(b) - 50 + fee.balance, 2)

		def paid():
			api.add_folio_payment(fee.name, "Cash", fee.balance)

		def forgiven():
			api.void_folio_charge(fee.name, fee.charges[0].name, "UT")

		def paid_by_its_link():
			payments.settle_payment_link(fee.name, its, fee.balance, reference="pay_hr501c")

		# (what happens to the fee, has it a link of its own, what the last room's link asks for, how that one ends)
		for settles, own_link, asks, state in (
				(paid, False, "due", "Annulled"), (forgiven, False, "due", "Annulled"), (paid, False, "own", "Open"),
				(paid, False, None, None), (paid, True, "due", "Annulled"), (paid_by_its_link, True, "due", "Annulled")):
			with self.subTest(settles=settles.__name__, own_link=own_link, asks=asks):
				frappe.db.savepoint("ut_hr501c")
				its = own_link and api.folio_payment_link(fee.name, amount=fee.balance)["link_id"]
				link = asks and api.folio_payment_link(folio, amount=account[asks])["link_id"]
				with patch("frappe.enqueue") as queue:
					settles()
				jobs = [c.kwargs["group"] for c in queue.call_args_list if c.args[:1] == ("kamra.payments.close_group_links",)]
				self.assertEqual(jobs, [self.g] if link else [])  # with no link, nothing is asked of the gateway
				for group in jobs:
					payments.close_group_links(group)
				self.assertAlmostEqual(api.stay_due(b), account["due"] - fee.balance, 2)
				self.assertEqual(link and frappe.db.get_value(payments.RECORD, {"link_id": link}, "state"), state)
				frappe.db.rollback(save_point="ut_hr501c")
				frappe.local.document_cache = {}

	def test_the_fee_of_the_last_room_counts_in_what_the_group_left_to_pay(self):  # HR-513
		from kamra import night_audit
		from kamra.localization import money_text
		frappe.db.set_value("Property", PROP, {"cancellation_fee": "First Night", "no_show_charge": "First Night", "free_cancel_days": 5})
		frappe.clear_document_cache("Property", PROP)
		for paid in (False, True):
			for end in (api.cancel_reservation, night_audit.eod_mark_no_show):
				with self.subTest(paid=paid, end=end.__name__):
					frappe.db.savepoint("ut_hr513")
					a, b = self.group(nights=1, master_index=0, master_pays="Room only")
					for x in (a, b):
						frappe.db.set_value("Reservation", x, "status", "Confirmed")
					api.amend_stay(b, d(1), d(2), confirm_price=1)
					api.check_in(a, room=self.rooms[0])
					post_room_night(frappe.get_doc("Reservation", a), d(0))
					self.last_day(1)
					frappe.db.set_value("Property", PROP, "business_date", d(1))
					api.check_out(a)
					if paid:
						api.add_folio_payment(self.bill, "Cash", flt(frappe.db.get_value("Folio", self.bill, "balance")))
					left = flt(frappe.db.get_value("Folio", self.bill, "balance"))
					end(b)
					fee = frappe.db.get_value("Folio", {"reservation": b, "folio_type": "Guest"}, ["name", "balance"], as_dict=True)
					self.assertEqual((left > 0, flt(fee.balance) > 0), (not paid, True))
					(bell,) = frappe.get_all("Kamra Notification", {"property": PROP, "module": "front-desk", "subject": (
						"like", "%Nobody of this group%")}, ["subject", "route"])
					self.assertIn(f"Left to collect: {money_text(PROP, left + flt(fee.balance))}.", bell.subject)
					self.assertEqual(bell.route, f"/billing/{fee.name if paid else self.bill}")
					frappe.db.rollback(save_point="ut_hr513")
					frappe.local.document_cache = {}
					self.at(d(0), *MODULES, "kamra.checkout")

	def test_the_fee_of_a_room_that_ended_first_is_told_when_the_last_one_leaves(self):  # 68A
		# `b`, that the group pays, does not come while `a`, that pays its own (a platform's card, or
		# its own charges), is in house: `a`'s check-out does not settle `b`'s fee (fees_with), so the
		# desk is told once when `a` leaves, as when `b` ends after it. A group that pays nobody, never.
		from kamra import night_audit
		from kamra.localization import money_text
		frappe.db.set_value("Property", PROP, {"cancellation_fee": "First Night", "no_show_charge": "First Night", "free_cancel_days": 5})
		frappe.clear_document_cache("Property", PROP)

		def bells():
			return frappe.get_all("Kamra Notification", {"property": PROP, "module": "front-desk", "subject": (
				"like", "%Nobody of this group%")}, ["subject", "route"])

		# (the main room, does `b` end before `a` leaves): is the desk told
		for main, first, told in ((0, True, True), (1, True, True), (None, True, False), (0, False, True), (1, False, True)):
			with self.subTest(main=main, first=first):
				frappe.db.savepoint("ut_68a")
				a, b = self.group(nights=1, **({} if main is None else {"master_index": main, "master_pays": "Room only"}))
				for x in (a, b):
					frappe.db.set_value("Reservation", x, "status", "Confirmed")
				frappe.db.set_value("Reservation", a, "pays_own_charges", 1)
				if not first:
					api.amend_stay(b, d(1), d(2), confirm_price=1)
				api.check_in(a, room=self.rooms[0])
				post_room_night(frappe.get_doc("Reservation", a), d(0))
				if first:
					night_audit.eod_mark_no_show(b)
					self.assertEqual(bells(), [])  # `a` is still in house
				self.last_day(1)
				frappe.db.set_value("Property", PROP, "business_date", d(1))
				self.leave(a)
				if not first:
					self.assertEqual(bells(), [])  # `b` is still to come
					night_audit.eod_mark_no_show(b)
				fee = frappe.db.get_value("Folio", {"reservation": b, "folio_type": "Guest"}, ["name", "balance"], as_dict=True)
				left = flt(frappe.db.get_value("Folio", self.bill, "balance"))
				self.assertGreater(flt(fee.balance), 0)
				said = bells()
				self.assertEqual(len(said), int(told), said)
				if told:
					self.assertIn(f"Left to collect: {money_text(PROP, left + flt(fee.balance))}.", said[0].subject)
					self.assertEqual(said[0].route, f"/billing/{self.bill if left else fee.name}")
				frappe.db.rollback(save_point="ut_68a")
				frappe.local.document_cache = {}
				self.at(d(0), *MODULES, "kamra.checkout")

	def test_the_desk_is_told_of_a_group_s_bill_nobody_is_left_to_settle(self):  # HR-501
		from kamra import channel_manager, night_audit
		from kamra.folio import run_night_audit
		from kamra.localization import money_text
		frappe.db.set_value("Property", PROP, {"cancellation_fee": "None", "no_show_charge": "None"})
		corp = _corp("UT Paid Shown Laundry Corp", 1, rules=("Laundry",))
		paid, main = {}, {"master_index": 0, "master_pays": "Room only"}

		def bells():
			return frappe.get_all("Kamra Notification", {"property": PROP, "module": "front-desk", "route": f"/billing/{self.bill}"}, pluck="subject")

		def channel(b):
			frappe.db.set_value("Reservation", b, {"source": "OTA", "channel": "Booking.com", "ota_ref": "UT501", "ota_collect": "Hotel"})
			conn = frappe.get_doc({"doctype": "Channel Manager Connection", "property": PROP, "provider": "AioSell",
			                       "active": 1, "external_property_id": "ut501"}).insert(ignore_permissions=True)
			channel_manager._apply_event(conn, {"event": "cancel", "ota_ref": "UT501", "booking_id": "UT501", "channel": "Booking.com"})

		def all_at_once(b):
			return api.group_cancel(self.g)["results"][-1]

		def audit(b):
			with patch("kamra.folio.nowdate", return_value=d(2)):
				run_night_audit(PROP)

		# (what is paid ahead on the bill, how the group is booked, an extra of the company, has the first stayed, how the other ends)
		for how, ahead, kw, extra, stayed, end in (
				("desk", 0, main, 0, True, api.cancel_reservation),
				("desk, over", 4000, paid, 0, True, api.cancel_reservation),
				("settled", 1000, paid, 0, True, api.cancel_reservation),
				("no-show", 0, main, 0, True, night_audit.eod_mark_no_show),
				("audit", 4000, paid, 0, True, audit),
				("channel", 0, main, 0, True, channel),
				("all at once", 4000, paid, 0, False, all_at_once),
				("company", 0, {**main, "company": corp}, 100, True, api.cancel_reservation)):
			with self.subTest(how=how):
				frappe.db.savepoint("ut_hr501b")
				a, b = self.group(nights=1, **kw)
				if ahead:
					api.add_folio_payment(self.bill, "Cash", ahead, kind="Advance")
				for x in (a, b):
					frappe.db.set_value("Reservation", x, "status", "Confirmed")
				if stayed:
					api.amend_stay(b, d(1), d(2), confirm_price=1)
					api.check_in(a, room=self.rooms[0])
					post_room_night(frappe.get_doc("Reservation", a), d(0))
					if extra:
						api.post_stay_charge(a, "Laundry", "UT washed", extra)
					self.last_day(1)
					frappe.db.set_value("Property", PROP, "business_date", d(1))
					api.check_out(a)
				self.assertEqual(bells(), [])  # the other one settles it
				out = end(b)
				balance = round(flt(frappe.db.get_value("Folio", self.bill, "balance")), 2)
				if how == "settled":
					self.assertEqual((balance, bells(), out.get("warning")), (0.0, [], None))
				else:
					part = api.group_detail(self.g)["master_folio_company_part"] if extra else 0.0
					self.assertEqual(part > 0, bool(extra))
					here = money_text(PROP, abs(round(balance - part, 2)))
					(said,) = bells()
					self.assertIn(f"To give back: {here}." if balance < 0 else f"Left to collect: {here}.", said)
					self.assertEqual(corp in said, bool(extra))
					if out:
						self.assertIn(out["warning"], said)
					# and it is settled from the bill it opens
					if balance < 0:
						api.refund_folio_payment(self.bill, -balance, "Cash", "UT")
					else:
						api.add_folio_payment(self.bill, "Cash", round(balance - part, 2))
					if part:
						ledger.city_ledger_transfer(self.bill, corp)
					api.close_folio(self.bill)
					self.assertEqual(frappe.db.get_value("Folio", self.bill, ["status", "balance"]), ("Closed", 0.0))
				frappe.db.rollback(save_point="ut_hr501b")
				frappe.local.document_cache = {}
				self.at(d(0), *MODULES, "kamra.checkout")

		# a bell that fails never stops the cancellation; a lost race does
		for error, status in ((ValueError, "Cancelled"), (frappe.QueryDeadlockError, "Confirmed")):
			a, b = self.group(nights=1)
			frappe.db.set_value("Reservation", b, "status", "Confirmed")
			frappe.db.savepoint("ut_hr501b")
			with patch("kamra.over_paid._group_left", side_effect=error):
				try:
					api._do_cancel(frappe.get_doc("Reservation", b))
				except frappe.QueryDeadlockError:
					frappe.db.rollback(save_point="ut_hr501b")
			self.assertEqual(frappe.db.get_value("Reservation", b, "status"), status)
			for x in (a, b):
				frappe.db.set_value("Reservation", x, "status", "Cancelled")
