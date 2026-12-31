"""A group with no company and no main room that pays on its bill (HR-448).

That bill pays the nights of every room from then on: at check-in none is asked
for again, and at check-out what the group paid is what its rooms cost, to the
cent, until the last one leaves. Each guest pays their own extras."""

from __future__ import annotations

from unittest.mock import patch

import frappe
from frappe.utils import flt

from kamra import api, cashier, checkin, checkout, ledger, payments
from kamra.channel_payments import to_collect
from kamra.folio import open_folio, post_room_night
from kamra.group_deposit import deposit_state, pays_rooms
from kamra.patches.v48 import group_bills_already_paid_pay_the_rooms as patch_groups
from kamra.tests.audit_fixtures import (
	TODAY,
	AuditTestCase,
	d,
	ensure_user,
	make_property,
	make_room,
	make_room_type,
)
from kamra.tests.test_bill_settlement import _corp
from kamra.tests.test_billing_approvals_split import set_setting

PROP = "UT Group Pays Hotel"


class GroupBillPaysRoomsTestCase(AuditTestCase):
	properties = (PROP,)

	def setUp(self):
		super().setUp()
		make_property(PROP, business_date=TODAY, booking_payment_mode="First night", country="India",
		              free_cancel_days=7, cancellation_fee="Full Stay")
		self.rt = make_room_type(PROP, "STD", base_price=1000)
		self.rooms = [make_room(PROP, self.rt, n) for n in ("101", "102", "103")]
		set_setting(PROP, "early_departure_fee", "None")
		self.day(0)

	def day(self, n):
		self.at(d(n), "kamra.folio", "kamra.business_date", "kamra.ledger", "kamra.checkin", "kamra.checkout", "kamra.api")
		frappe.db.set_value("Property", PROP, "business_date", d(n))
		frappe.clear_document_cache("Property", PROP)

	def group(self, wait=False, **kw):
		"""Three rooms; `wait`: as the desk books them, waiting for their money."""
		out = api.create_group_booking(PROP, "UT Friends", d(0), d(2), [{"room_type": self.rt, "count": 3, "adults": 2}],
		                               guest_name="UT Friends", phone="+910000045611", **kw)
		self.assertEqual(len(out["created"]), 3, out["skipped"])
		self.g, self.stays = out["group_booking"], out["created"]
		for name in self.stays:
			if self.field(name, "status") == "Pending Payment" and not wait:
				api.confirm_pending_reservation(name)
		self.bill = api.group_master_folio(self.g)["folio"]
		return self.stays

	def field(self, name, field="amount_after_tax"):
		return frappe.db.get_value("Reservation", name, field)

	def cost(self, *names):
		return round(sum(flt(self.field(n)) for n in names or self.stays), 2)

	def arrive(self, *names):
		for name in names or self.stays:
			api.check_in(name, room=self.rooms[self.stays.index(name)])

	def night(self, n, *names):
		self.day(n)
		for name in names or self.stays:
			post_room_night(frappe.get_doc("Reservation", name), d(n))

	def own_bill(self, name):
		return frappe.db.get_value("Folio", {"reservation": name, "folio_type": "Guest"})

	def leave(self, name, collect=0.0, refund=0.0):
		"""Check the room out as the desk does; what the sheet asks for is `collect` and `refund`."""
		ctx = checkout.checkout_context(name)
		self.assertAlmostEqual(sum(x["amount"] for x in ctx["collect"]), collect, 2, ctx["collect"])
		self.assertAlmostEqual(sum(x["amount"] for x in ctx["refunds"]), refund, 2, ctx["refunds"])
		for x in ctx["collect"]:
			api.add_folio_payment(x["folio"], "Cash", x["amount"])
		if refund:
			from kamra.folio import post_remaining_nights
			post_remaining_nights(frappe.get_doc("Reservation", name))
		for x in ctx["refunds"]:
			api.refund_folio_payment(x["folio"], x["amount"], x["mode"], "UT not used")
		api.check_out(name)

	def even(self, paid):
		"""Every bill of the group at 0, what came in is `paid`, and nothing is left
		held in the Deposit ledger."""
		rows = frappe.get_all("Folio", fields=["name", "folio_type", "balance", "payments_total"],
		                      filters={"reservation": ("in", self.stays)})
		self.assertEqual([r for r in rows if abs(flt(r.balance)) > 0.009], [])
		self.assertAlmostEqual(sum(flt(r.payments_total) for r in rows), paid, 2)
		self.assertEqual(ledger.folio_reconciliation(PROP)["folios"], [])
		held = frappe.db.sql("SELECT SUM(credit - debit) FROM `tabFolio Ledger Entry` "
		                     "WHERE property = %s AND ledger = 'Deposit'", PROP)[0][0]
		self.assertAlmostEqual(flt(held), 0, 2)

	def test_paid_before_arriving(self):
		self.group()
		self.assertFalse(pays_rooms(self.g))
		flow = checkin.checkin_flow(self.stays[0])
		self.assertEqual(flow["billing"]["payer"], "Guest")
		self.assertGreater(flow["deposit"]["advance_due"], 0)
		api.add_folio_payment(self.bill, "Card", self.cost(), kind="Advance")
		self.assertTrue(pays_rooms(self.g))
		self.assertTrue(api.group_detail(self.g)["group"]["bill_pays_rooms"])
		for name in self.stays:
			flow = checkin.checkin_flow(name)
			self.assertEqual((flow["billing"]["payer"], flow["billing"]["balance_due"]), ("Group", 0.0))
			self.assertEqual((flow["deposit"]["advance_due"], flow["deposit"]["satisfied"]), (0.0, True))
			self.assertEqual(api.reservation_detail(name)["deposit"]["due"], 0.0)
		self.arrive()
		self.night(0)
		extra = api.post_stay_charge(self.stays[1], "Minibar", "UT water", 50)
		self.assertEqual(extra["folio_type"], "Guest")
		extra = flt(frappe.db.get_value("Folio", extra["folio"], "balance"))
		self.night(1)
		self.day(2)
		total = self.cost()
		self.leave(self.stays[0])  # the bill hangs from it, and nobody is paid back with the others in
		self.leave(self.stays[1], collect=extra)
		self.leave(self.stays[2])
		self.even(total + extra)

	def test_a_third_before_and_the_rest_at_the_last_check_out(self):
		self.group()
		third = round(self.cost() / 3, 2)
		payments.settle_payment_link(self.bill, "ut_group_link", third)  # by its link
		self.assertTrue(pays_rooms(self.g))
		self.arrive()
		self.night(0)
		self.night(1)
		self.day(2)
		total = self.cost()
		self.leave(self.stays[0])
		self.leave(self.stays[1])
		with self.assertRaises(frappe.ValidationError):
			api.check_out(self.stays[2])
		self.leave(self.stays[2], collect=round(total - third, 2))
		self.even(total)

	def test_paid_with_a_room_in_and_its_nights_on_its_own_bill(self):
		self.group()
		self.arrive(self.stays[0], self.stays[1])
		self.night(0, self.stays[0], self.stays[1])
		one = flt(frappe.db.get_value("Folio", self.own_bill(self.stays[0]), "balance"))
		self.assertGreater(one, 0)
		api.add_folio_payment(self.own_bill(self.stays[0]), "Cash", one)  # it paid its night, the other did not
		out = api.add_folio_payment(self.bill, "Card", self.cost() - one)
		self.assertAlmostEqual(out["grand_total"], 2 * one, 2)  # both nights are there
		self.assertEqual([flt(frappe.db.get_value("Folio", self.own_bill(n), "balance")) for n in self.stays[:2]], [0, 0])
		self.arrive(self.stays[2])
		post_room_night(frappe.get_doc("Reservation", self.stays[2]), d(0))
		self.night(1)
		self.day(2)
		total = self.cost()
		for name in self.stays:
			self.leave(name)
		self.even(total)

	def test_one_paid_its_own_link(self):
		self.group()
		first, total = self.stays[0], self.cost()
		own = flt(self.field(first))
		payments.settle_payment_link(api.record_advance(first, own / 2, "Card")["folio"], "ut_own_link", own / 2)
		api.add_folio_payment(self.bill, "Card", total - own, kind="Advance")
		self.arrive()
		self.night(0)
		self.night(1)
		self.day(2)
		for name in self.stays:  # it leaves first: what it paid stays with its nights
			self.leave(name)
		self.even(total)

	def test_one_is_cancelled_and_one_leaves_early(self):
		self.group()
		total = self.cost()
		api.add_folio_payment(self.bill, "Card", total, kind="Advance")
		api.cancel_reservation(self.stays[0], reason="Guest request", waive_fee=1)  # the bill hangs from it
		self.arrive(self.stays[1], self.stays[2])
		self.night(0, *self.stays[1:])
		self.day(1)
		api.early_departure(self.stays[1], "Flight changed")
		self.leave(self.stays[1])
		self.night(1, self.stays[2])
		self.day(2)
		stayed = self.cost(*self.stays[1:])
		self.assertLess(stayed, total)
		self.leave(self.stays[2], refund=round(total - stayed, 2))
		self.even(stayed)

	def test_the_fee_of_a_late_cancellation_is_paid_with_the_group_s_money(self):
		self.group()
		total = self.cost()
		api.add_folio_payment(self.bill, "Card", total, kind="Advance")
		fee = api.cancel_reservation(self.stays[1], reason="Guest request")["fee"]
		self.assertGreater(fee, 0)
		self.assertAlmostEqual(flt(frappe.db.get_value("Folio", self.own_bill(self.stays[1]), "balance")), 0, 2)
		self.assertEqual(ledger.folio_reconciliation(PROP)["folios"], [])
		rest = (self.stays[0], self.stays[2])
		self.arrive(*rest)
		self.night(0, *rest)
		self.night(1, *rest)
		self.day(2)
		self.leave(rest[0])
		self.leave(rest[1], refund=round(total - fee - self.cost(*rest), 2))
		self.even(self.cost(*rest) + fee)

	def test_with_a_voucher_and_another_tax_in_one_room(self):
		code = frappe.get_doc({"doctype": "Discount Voucher", "property": PROP, "voucher_code": "UTGROUP10",
		                       "discount_type": "Percent", "value": 10, "valid_from": d(-1), "valid_to": d(30),
		                       "max_uses": 9}).insert(ignore_permissions=True).voucher_code
		self.group()
		for name in self.stays:
			res = frappe.get_doc("Reservation", name)
			res.voucher_code = code
			res.save(ignore_permissions=True)
		paid = self.cost()
		api.add_folio_payment(self.bill, "Card", paid, kind="Advance")
		self.arrive()
		self.night(0)
		# the document of one guest puts 10 % on their nights, the billed one too
		res = frappe.get_doc("Reservation", self.stays[1])
		from kamra.folio import charged_nights, post_rate_lines
		night = charged_nights(res.name)[d(0)]
		self.assertGreater(night["base"], 0)
		for row in res.night_rates:
			frappe.db.set_value("Reservation Night Rate", row.name, "gst_rate", 10)
		before = flt(res.amount_before_tax)
		frappe.db.set_value("Reservation", res.name, {"tax_amount": before * 0.1, "amount_after_tax": before * 1.1})
		line = frappe.db.get_value("Folio Charge", {"reservation": res.name, "charge_type": "Room"}, ["parent", "gst_rate"])
		self.assertEqual(line[0], self.bill)
		res.reload()
		post_rate_lines(res, [
			{"folio": self.bill, "night": d(0), "amount": -night["base"], "gst_rate": line[1], "description": "UT tax off"},
			{"folio": self.bill, "night": d(0), "amount": night["base"], "gst_rate": 10, "description": "UT tax on"}])
		self.night(1)
		self.day(2)
		for name in self.stays[:2]:
			self.leave(name)
		ctx = checkout.checkout_context(self.stays[2])
		bill = next(f for f in ctx["folios"] if f["folio"] == self.bill)
		self.leave(self.stays[2], collect=max(0.0, bill["balance"]), refund=max(0.0, -bill["balance"]))
		self.even(bill["grand_total"])

	def test_what_the_desk_is_answered_asks_the_room_for_nothing_as_its_page(self):
		"""Revision 2f, F-4: after an action on a room the group's bill pays, the answer's advance box is the
		reservation page's (group_deposit.deposit_state), not the room's own «paid 0, due 2,000»."""
		self.group()
		api.add_folio_payment(self.bill, "Card", self.cost(), kind="Advance")
		name = self.stays[0]
		self.assertGreater(api._deposit_state(frappe.get_doc("Reservation", name))["due"], 0)
		self.assertEqual(api.reservation_detail(name)["deposit"]["due"], 0.0)
		total = flt(self.field(name))
		self.assertEqual(api.set_stay_total(name, total=total, seen_total=total)["deposit"]["due"], 0.0)

	def test_given_back_before_arriving_each_room_pays_its_own_again(self):
		self.group()
		total = self.cost()
		api.add_folio_payment(self.bill, "Cash", total, kind="Advance")
		api.refund_folio_payment(self.bill, total, "Cash", "UT change of plans")
		self.assertFalse(pays_rooms(self.g))
		self.assertGreater(deposit_state(frappe.get_doc("Reservation", self.stays[0]))["due"], 0)

	def test_money_for_something_else_does_not_take_the_rooms(self):
		self.group()
		api.add_folio_charge(self.bill, "Laundry", "UT dinner", 100)
		api.add_folio_payment(self.bill, "Cash", flt(frappe.db.get_value("Folio", self.bill, "balance")))
		self.assertFalse(pays_rooms(self.g))

	def test_a_group_with_a_main_room_is_as_it_was(self):
		self.group(master_index=0, master_pays="Room only")
		# the main room is asked for it, not the room it pays (HR lote 45)
		self.assertEqual([checkin.checkin_flow(x)["deposit"]["advance_due"] > 0 for x in self.stays[:2]], [True, False])
		api.add_folio_payment(self.bill, "Card", self.cost(), kind="Advance")
		self.assertFalse(frappe.db.get_value("Group Booking", self.g, "bill_pays_rooms"))
		flow = checkin.checkin_flow(self.stays[1])  # covered by the group: nothing to take here
		self.assertEqual((flow["deposit"]["advance_due"], flow["deposit"]["satisfied"]), (0.0, True))
		self.arrive()
		self.assertNotIn(self.bill, [f["name"] for f in checkout.settlement_position(self.stays[0])["folios"]])

	def test_the_patch_takes_the_groups_that_paid_before(self):
		"""With a company without credit too, and a late cancellation nobody had paid."""
		for company in (None, _corp("UT Group Pays Patch", 0)):
			for fee in (False, True):
				with self.subTest(company=company, fee=fee):
					frappe.db.savepoint("ut_patch")
					self.day(0)
					a, b, c = self.group(**({"company": company} if company else {}))
					total = self.cost()
					api.add_folio_payment(self.bill, "Card", total, kind="Advance")
					frappe.db.set_value("Group Booking", self.g, "bill_pays_rooms", 0)  # as it was paid before
					if fee:
						api.cancel_reservation(c)
						self.assertGreater(flt(frappe.db.get_value("Folio", self.own_bill(c), "balance")), 0)
					here = (a, b) if fee else (a, b, c)
					self.arrive(*here)
					self.night(0, *here)
					self.assertGreater(flt(frappe.db.get_value("Folio", self.own_bill(a), "balance")), 0)
					patch_groups.execute()
					patch_groups.execute()
					self.night(1, *here)
					self.day(2)
					for name in here:
						self.leave(name)
					self.even(total)
					frappe.db.rollback(save_point="ut_patch")
					frappe.local.document_cache = {}

	# --- a fee by the way, a main room that does not come, a company (D-1 to D-5) ---

	def refunds(self):
		return [(r["folio"], r["amount"]) for r in to_collect(PROP)["rows"]
		        if r["state"] == "refund" and r["name"] in self.stays]

	def stay_and_leave(self, names, last=0.0):
		"""Two nights for each; the last one to leave pays `last`, nobody else anything."""
		self.night(0, *names)
		self.night(1, *names)
		self.day(2)
		for name in names:
			self.leave(name, collect=last if name == names[-1] else 0.0)

	def test_a_fee_already_paid_and_taken_off_is_given_back_once(self):
		for by_gateway in (False, True):
			with self.subTest(by_gateway=by_gateway):
				frappe.db.savepoint("ut_fee_off")
				a, b, c = self.group()
				payments.settle_payment_link(self.bill, "ut_link", self.cost(), reference="ut_pay")
				fee = api.cancel_reservation(c)["fee"]
				self.assertEqual(self.refunds(), [])
				folio = self.own_bill(c)
				api.void_folio_charge(folio, frappe.get_doc("Folio", folio).charges[0].name, "UT forgiven")
				# no room settles the group's bill while two are to come: it is told on the one that stays (told_on, 68N-9)
				self.assertEqual(self.refunds(), [])
				self.arrive(a, b)
				self.night(0, a, b)
				self.night(1, a, b)
				self.day(2)
				self.leave(a)
				self.assertEqual(self.refunds(), [(self.bill, fee)])
				self.assertEqual([r["name"] for r in to_collect(PROP)["rows"] if r["folio"] == self.bill], [b])
				if by_gateway:
					payments.record_gateway_refund(self.bill, payments.gateway_refund_reference(
						"refund", "ut_pay", "1"), fee, "Payment Link", "UT")
				else:
					api.refund_folio_payment(self.bill, fee, "Cash", "UT")
				self.assertEqual(self.refunds(), [])
				self.leave(b)
				self.even(self.cost(a, b))
				frappe.db.rollback(save_point="ut_fee_off")
				frappe.local.document_cache = {}

	def test_a_fee_from_before_the_payment_is_paid_with_it(self):
		a, b, c = self.group()
		total = self.cost()
		api.cancel_reservation(c)
		self.arrive(a, b)
		api.add_folio_payment(self.bill, "Cash", total)
		self.assertAlmostEqual(flt(frappe.db.get_value("Folio", self.own_bill(c), "balance")), 0, 2)
		self.stay_and_leave((a, b))
		self.even(total)

	def test_the_fee_of_the_main_room_is_paid_with_the_money_of_the_bill(self):
		main, b, c = self.group(master_index=0)
		total = self.cost()
		payments.settle_payment_link(self.bill, "ut_link", total)
		api.cancel_reservation(main)
		self.assertAlmostEqual(flt(frappe.db.get_value("Folio", self.own_bill(main), "balance")), 0, 2)
		self.assertEqual(self.refunds(), [])
		self.arrive(b, c)
		self.stay_and_leave((b, c))
		self.even(total)

	def test_the_main_room_does_not_come_and_the_last_one_pays_the_rest(self):
		main, b, c = self.group(master_index=0)
		api.record_advance(main, self.cost(main), "Cash")
		api.cancel_reservation(main, waive_fee=1)
		self.arrive(b, c)
		self.stay_and_leave((b, c), last=self.cost(c))
		self.even(self.cost(b, c))

	def test_a_company_that_paid_ahead_pays_its_rooms(self):
		for credit in (0, 1):
			with self.subTest(credit=credit):
				frappe.db.savepoint("ut_company")
				a, b, c = self.group(company=_corp(f"UT Group Pays Corp {credit}", credit))
				total = self.cost()
				api.add_folio_payment(self.bill, "Bank Transfer", total, kind="Advance")
				self.arrive(a, b)
				api.cancel_reservation(c)
				self.stay_and_leave((a, b))
				self.even(total)
				frappe.db.rollback(save_point="ut_company")
				frappe.local.document_cache = {}

	def test_the_desk_opens_the_bills_of_a_room_in_every_kind_of_group(self):
		for kind, kw in (("main", {"master_index": 0}), ("bill", {}),
		                 ("company", {"company": _corp("UT Group Pays Plain", 0)}),
		                 ("credit", {"company": _corp("UT Group Pays Credit", 1)})):
			with self.subTest(kind=kind):
				frappe.db.savepoint("ut_folios")
				try:
					a, b, _c = self.group(**kw)
					for name in (a, b):
						rows = api.reservation_folios(name)
						group = [r for r in rows if r.folio_type == "Group"]
						self.assertEqual([r.name for r in group], [self.bill], rows)
						# what is paid there pays the rooms, unless a main room or a company with credit does
						self.assertEqual(group[0]["pays_rooms"], kind in ("bill", "company"), rows)
				finally:
					frappe.db.rollback(save_point="ut_folios")
					frappe.local.document_cache = {}

	def test_the_last_one_to_leave_pays_the_fee_the_group_s_money_did_not(self):
		for kind, kw in (("main", {"master_index": 0}), ("bill", {}),
		                 ("company", {"company": _corp("UT Group Pays Plain", 0)}),
		                 ("credit", {"company": _corp("UT Group Pays Credit", 1)})):
			with self.subTest(kind=kind):
				frappe.db.savepoint("ut_fee_left")
				try:
					a, b, c = self.group(**kw)
					api.add_folio_payment(self.bill, "Cash", 100, kind="Advance")
					fee = api.cancel_reservation(c, waive_fee=0)["fee"]
					self.assertGreater(fee, 100)
					self.arrive(a, b)
					self.night(0, a, b)
					self.night(1, a, b)
					self.day(2)
					# a company with credit takes the fee with the group's bill, on the city ledger
					last = 0.0 if kind == "credit" else round(self.cost(a, b) + fee - 100, 2)
					self.leave(a)
					self.assertAlmostEqual(flt(api._stay_balance(b)["due"]), last, 2)
					self.leave(b, collect=last)
					self.even(self.cost(a, b) + fee)
				finally:
					frappe.db.rollback(save_point="ut_fee_left")
					frappe.local.document_cache = {}

	def test_before_arriving_the_main_room_is_asked_for_what_the_group_lacks(self):
		main, b, c = self.group(master_index=0)
		api.add_folio_payment(self.bill, "Cash", 500, kind="Advance")
		lacks = round(self.cost() - 500, 2)
		self.assertEqual([flt(api._stay_balance(x)["due"]) for x in (main, b, c)], [lacks, 0.0, 0.0])
		self.assertAlmostEqual(flt(checkin.build_context(frappe.get_doc("Reservation", b))["billing"]["balance_due"]), 0, 2)
		api.check_in(b, room=self.rooms[1])
		self.assertEqual([flt(api._stay_balance(x)["due"]) for x in (main, c)], [lacks, 0.0])
		# the main room does not come: each room that does is asked for its part again
		api.cancel_reservation(main, waive_fee=1)
		self.assertAlmostEqual(flt(api._stay_balance(c)["due"]), self.cost(c), 2)

	def test_nights_billed_ahead_on_a_room_s_own_bill_go_to_the_group_s(self):
		_a, b, _c = self.group(company=_corp("UT Group Pays Plain", 0))
		ledger.force_advance_bill(b, "entire")
		self.assertGreater(flt(frappe.db.get_value("Folio", self.own_bill(b), "balance")), 0)
		total = self.cost()
		api.add_folio_payment(self.bill, "Cash", total, kind="Advance")
		self.assertTrue(pays_rooms(self.g))
		# its nights are the group's: nothing over on the bill, nothing owed on its own
		self.assertAlmostEqual(flt(frappe.db.get_value("Folio", self.own_bill(b), "balance")), 0, 2)
		self.assertEqual(self.refunds(), [])
		self.arrive()
		self.stay_and_leave(self.stays)
		self.even(total)

	def test_what_a_room_paid_below_its_nights_pays_the_fee_of_the_main_room(self):
		from kamra.folio import open_folio
		main, b, c = self.group(master_index=0)
		fee = api.cancel_reservation(main, waive_fee=0)["fee"]
		self.assertAlmostEqual(fee, self.cost(main), 2)
		api.cancel_reservation(c, waive_fee=1)
		ledger.force_advance_bill(b, "entire")  # its nights on the bill already
		api.add_folio_payment(open_folio(frappe.get_doc("Reservation", b)), "Cash", 1500, kind="Advance")
		api.add_folio_payment(self.bill, "Cash", 1000, kind="Advance")
		# b paid less than its nights: nothing of it is b's while the main room's fee is unpaid
		self.assertEqual(self.refunds(), [])
		self.arrive(b)
		self.stay_and_leave((b,), last=round(self.cost(b) + fee - 2500, 2))
		self.even(round(self.cost(b) + fee, 2))

	def test_what_the_main_room_paid_for_the_group_confirms_the_others(self):
		"""Dev, LOTE 33 (G18a): the main room paid all the rooms by its link, the
		others stayed Pending Payment, and one cancelled late went without a fee."""
		main, b, c = self.group(master_index=0, wait=True)
		self.assertEqual({self.field(x, "status") for x in (b, c)}, {"Pending Payment"})
		total = self.cost()
		payments.settle_payment_link(open_folio(frappe.get_doc("Reservation", main)), "ut_main_link", total,
		                             reference="ut_main_pay")
		self.assertEqual([self.field(x, "status") for x in (main, b, c)], ["Confirmed"] * 3)
		self.assertEqual([deposit_state(frappe.get_doc("Reservation", x))["due"] for x in (main, b, c)], [0.0] * 3)
		fee = api.cancel_reservation(b, reason="Guest request")["fee"]  # inside the 7 days
		self.assertAlmostEqual(fee, self.cost(b), 2)
		self.assertEqual([r for r in to_collect(PROP)["rows"] if r["name"] in self.stays and r["state"] == "refund"], [])
		self.arrive(main, c)
		self.night(0, main, c)
		self.night(1, main, c)
		self.day(2)
		self.leave(c)
		self.leave(main)
		self.even(total)

	def test_the_main_room_s_link_is_for_the_advance_of_the_group(self):
		"""Dev, LOTE 33 (E-4): the main room's link with no amount was for its own
		room, while its booking asked for the group's."""
		frappe.get_doc({"doctype": "Payment Gateway Settings", "property": PROP, "gateway": "Razorpay",
		                "enabled": 1, "test_mode": 1}).insert(ignore_permissions=True)
		main, b, c = self.group(master_index=0, wait=True)
		api.add_folio_payment(self.bill, "Cash", 100, kind="Advance")
		asked = round(sum(api._deposit_state(frappe.get_doc("Reservation", x))["due"] for x in self.stays) - 100, 2)
		self.assertGreater(asked, flt(api._deposit_state(frappe.get_doc("Reservation", main))["due"]))
		self.assertEqual(api.reservation_detail(main)["deposit"]["due"], asked)
		link = api.deposit_payment_link(main)
		self.assertEqual(link["amount"], asked)
		self.assertEqual(link["deposit"]["due"], asked)
		payments.settle_payment_link(open_folio(frappe.get_doc("Reservation", main)), link["link_id"], asked, reference="ut_main_pay")
		self.assertEqual([self.field(x, "status") for x in (main, b, c)], ["Confirmed"] * 3)
		self.assertEqual(api.reservation_detail(main)["deposit"]["due"], 0.0)

	def test_rooms_priced_with_cents_cost_the_group_what_they_were_booked_for(self):
		"""Dev, LOTE 33: with nightly prices with cents and a tax of 10%, each room
		ends in half a cent; the bill of the group added two halves into a cent less
		than its bookings, and the last one to leave was given it back."""
		rt = make_room_type(PROP, "IVA", base_price=1000, tax_percent=10)
		rooms = [make_room(PROP, rt, n) for n in ("201", "202")]
		out = api.create_group_booking(PROP, "UT Cents", d(0), d(2), [
			{"room_type": rt, "count": 1, "adults": 2, "night_prices": [{"date": d(0), "price": p}, {"date": d(1), "price": q}]}
			for p, q in ((187.37, 192.48), (188.40, 193.55))], guest_name="UT Cents", phone="+910000045611")
		self.g, self.stays = out["group_booking"], out["created"]
		for name in self.stays:
			if self.field(name, "status") == "Pending Payment":
				api.confirm_pending_reservation(name)
		# 379.85 and 381.95 a stay, 417.835 and 420.145 with the tax: as the guests see them
		self.assertEqual([flt(self.field(x)) for x in self.stays], [417.84, 420.15])
		bill = api.group_master_folio(self.g)["folio"]
		api.add_folio_payment(bill, "Card", 837.99, kind="Advance")
		for name, room in zip(self.stays, rooms, strict=True):
			api.check_in(name, room=room)
		self.night(0)
		self.night(1)
		self.day(2)
		self.assertEqual(flt(frappe.db.get_value("Folio", bill, "grand_total")), 837.99)
		self.leave(self.stays[0])
		self.leave(self.stays[1])
		self.even(837.99)

	def test_the_sheet_closes_the_stay_s_settled_bills_without_a_till(self):
		"""HR, 31-12: the check-out had a step that asked for an open till only to close the guest's bill. The sheet's
		check-out closes it, whatever the till is: the stay's own at zero, never the group's nor one with money on it;
		one that cannot be closed stays open, and the guest has left all the same."""
		self.group()
		api.add_folio_payment(self.bill, "Card", self.cost(), kind="Advance")
		self.arrive()
		self.night(0)
		own = {}
		for name in self.stays:
			own[name] = api.post_stay_charge(name, "Minibar", "UT water", 50)["folio"]
			api.add_folio_payment(own[name], "Cash", flt(frappe.db.get_value("Folio", own[name], "balance")))
		self.night(1)
		self.day(2)
		first, second, last = self.stays
		owes = frappe.get_doc({"doctype": "Folio", "property": PROP, "reservation": first, "folio_type": "Extra", "charges": [
			{"posting_date": d(2), "charge_type": "Misc", "description": "UT", "qty": 1, "rate": 9, "amount": 9}]})
		status = lambda folio: frappe.db.get_value("Folio", folio, "status")
		self.addCleanup(frappe.set_user, "Administrator")
		frappe.set_user(ensure_user("ut-sheet-desk@example.com", ["Front Desk"]))
		with self.assertRaises(frappe.ValidationError):
			cashier.require_open_session(PROP)  # no till of theirs
		with patch("kamra.folio.close_folio", side_effect=frappe.ValidationError("UT cannot close")):
			api.check_out(second, close_bills=1)
		self.assertEqual((self.field(second, "status"), status(own[second])), ("Checked Out", "Open"))
		self.assertTrue(frappe.db.exists("Error Log", {"method": ("like", f"%{own[second]}%")}))
		# one that waited too long for another stays open too; only a transaction the database dropped goes up, to be made again
		with patch("kamra.folio.close_folio", side_effect=frappe.QueryTimeoutError("UT waited")):
			checkout.close_settled_bills(frappe.get_doc("Reservation", second))
		self.assertEqual(status(own[second]), "Open")
		with patch("kamra.folio.close_folio", side_effect=frappe.QueryDeadlockError("UT dropped")), \
				self.assertRaises(frappe.QueryDeadlockError):
			checkout.close_settled_bills(frappe.get_doc("Reservation", second))
		api.check_out(first, close_bills=1)
		owes.insert(ignore_permissions=True)
		checkout.close_settled_bills(frappe.get_doc("Reservation", first))
		self.assertEqual((status(own[first]), status(owes.name)), ("Closed", "Open"))
		self.assertTrue(frappe.db.get_value("Folio", own[first], "invoice_number"))
		api.check_out(last, close_bills=1)
		self.assertEqual((status(own[last]), status(self.bill)), ("Closed", "Open"))
