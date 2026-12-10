"""What is owed or to be given back is always in a list, and never twice (HR-461).

Each case is money somebody would lose: a cancelled booking nobody refunds, a
guest in house asked for nothing until the door, a group asked to pay again for
nights its main room already paid, a refund no payment explains."""

from __future__ import annotations

import frappe
from frappe.utils import add_days, nowdate

from kamra import api, checkout, payments
from kamra import channel_payments as cp
from kamra.folio import apply_no_show, open_folio, open_group_folio, post_remaining_nights, post_room_night
from kamra.tests.audit_fixtures import (AuditTestCase, guest_folio, make_guest, make_property, make_reservation,
                                        make_room, make_room_type)
from kamra.tests.test_bill_settlement import _corp
from kamra.tests.test_billing_approvals_split import set_setting

PROP = "UT HR461 Cuentas"


def d(offset: int) -> str:
	"""A day from today: a guest can only check in on theirs."""
	return str(add_days(nowdate(), offset))


class OwedAndRefundsTestCase(AuditTestCase):
	properties = (PROP,)

	def setUp(self):
		super().setUp()
		make_property(PROP, free_cancel_days=5, cancellation_fee="First Night")
		self.rt = make_room_type(PROP, "H461", base_price=500)
		self.rooms = [make_room(PROP, self.rt, str(n)) for n in (461, 462)]

	def book(self, ci=20, nights=2, i=0, **fields):
		return make_reservation(PROP, self.rt, d(ci), d(ci + nights), room=self.rooms[i],
		                        guest=make_guest(f"UT HR461 {i}"), auto_price=1, **fields)

	def total(self, name):
		return round(float(frappe.db.get_value("Reservation", name, "amount_after_tax")), 2)

	def listed(self, name):
		return next((r for r in cp.to_collect(PROP)["rows"] if r["name"] == name), None)

	def notice(self, name):
		return cp.collection(frappe.get_doc("Reservation", name), api._stay_balance(name))

	def position(self, name):
		pos = checkout.settlement_position(name)
		return pos["owed"], pos["refund_due"]

	# --- B-8 ------------------------------------------------------------------

	def test_a_direct_booking_cancelled_in_time_is_to_refund_until_it_is(self):
		res = self.book()
		total = self.total(res.name)
		api.record_advance(res.name, total, "Cash", reference="UT")
		self.assertIsNone(self.listed(res.name))
		api.cancel_reservation(res.name)
		row = self.listed(res.name)
		self.assertEqual((row["state"], row["amount"]), ("refund", total))
		self.assertEqual((self.notice(res.name)["state"], self.notice(res.name)["refund"]), ("refund_due", total))
		api.refund_folio_payment(guest_folio(res.name), total, "Cash", "cancelled in time")
		self.assertIsNone(self.listed(res.name))
		self.assertIsNone(self.notice(res.name))

	def test_a_booking_paid_twice_is_to_refund_also_in_house(self):
		res = self.book(ci=0)
		total = self.total(res.name)
		api.record_advance(res.name, total, "Cash", reference="UT 1")
		api.record_advance(res.name, total, "Cash", reference="UT 2")
		self.assertEqual(self.listed(res.name)["amount"], total)
		api.check_in(res.name, room=self.rooms[0])
		self.assertEqual((self.listed(res.name)["state"], self.listed(res.name)["amount"]), ("refund", total))
		api.refund_folio_payment(guest_folio(res.name), total, "Cash", "paid twice")
		self.assertIsNone(self.listed(res.name))
		post_remaining_nights(frappe.get_doc("Reservation", res.name))
		self.assertEqual(self.position(res.name), (0.0, 0.0))

	# --- C-9 ------------------------------------------------------------------

	def test_a_guest_in_house_owes_what_the_check_out_will_ask(self):
		res = self.book(ci=0)
		api.record_advance(res.name, self.total(res.name), "Cash", reference="UT")
		api.check_in(res.name, room=self.rooms[0])
		folio = guest_folio(res.name)
		self.assertLess(float(frappe.db.get_value("Folio", folio, "balance")), 0)
		self.assertEqual(api.reservation_detail(res.name)["money"]["due"], 0.0)
		self.assertEqual(api.folio_invoice(folio)["at_checkout"], {"due": 0.0, "credit": 0.0})
		before = float(frappe.db.get_value("Folio", folio, "grand_total"))
		api.add_folio_charge(folio, "Misc", "Airport transfer", 40)
		extra = round(float(frappe.db.get_value("Folio", folio, "grand_total")) - before, 2)
		self.assertEqual(api.reservation_detail(res.name)["money"]["due"], extra)
		self.assertEqual(api.folio_invoice(folio)["at_checkout"], {"due": extra, "credit": 0.0})
		self.assertEqual(api._stay_balances([res.name])[res.name]["due"], extra)
		api.add_folio_payment(folio, "Cash", extra)
		post_remaining_nights(frappe.get_doc("Reservation", res.name))
		self.assertEqual(self.position(res.name), (0.0, 0.0))

	# --- C-14 -----------------------------------------------------------------

	def group(self, **fields):
		g = frappe.get_doc({"doctype": "Group Booking", "property": PROP, "group_name": "UT HR461",
		                    "check_in_date": d(0), "check_out_date": d(2), **fields})
		return g.insert(ignore_permissions=True)

	def test_the_main_room_paid_the_group_and_nobody_is_asked_again(self):
		group = self.group()
		main, other = (self.book(ci=0, i=i, group_booking=group.name) for i in (0, 1))
		group.db_set({"master_reservation": main.name, "master_pays": "Room only"})
		both = round(self.total(main.name) + self.total(other.name), 2)
		api.record_advance(main.name, both, "Cash", reference="UT")
		self.assertIsNone(self.listed(main.name))  # it is the other room's money: nothing to give back
		for res, room in zip((main, other), self.rooms, strict=True):
			api.check_in(res.name, room=room)
		self.assertIsNone(self.listed(main.name))
		for res in (main, other):
			post_remaining_nights(frappe.get_doc("Reservation", res.name))
			self.assertEqual(self.position(res.name), (0.0, 0.0))
		bill = frappe.get_doc("Folio", {"group_booking": group.name, "folio_type": "Group"})
		self.assertEqual((round(bill.grand_total, 2), round(bill.payments_total, 2), bill.balance), (both, both, 0.0))
		# once: posting again moves nothing
		post_remaining_nights(frappe.get_doc("Reservation", main.name))
		self.assertEqual(float(frappe.db.get_value("Folio", bill.name, "payments_total")), both)

	# --- a group whose main room pays, when a room of it ends -----------------

	def paid_by_main(self, ci=0, **fields):
		"""(group, main, other, what each costs): late to cancel, and the whole stay is the fee."""
		frappe.db.set_value("Property", PROP, {"cancellation_fee": "Full Stay", "no_show_charge": "Full Stay"})
		frappe.clear_document_cache("Property", PROP)
		set_setting(PROP, "early_departure_fee", "All Nights")
		group = self.group(check_in_date=d(ci), check_out_date=d(ci + 2))
		main, other = (self.book(ci=ci, i=i, group_booking=group.name) for i in (0, 1))
		group.db_set({"master_reservation": main.name, "master_pays": "Room only"})
		return group, main, other, self.total(main.name)

	def kept(self, group):
		"""(what the hotel has of the group, what the group's folios cost, what is open on any of them)"""
		rooms = frappe.get_all("Reservation", filters={"group_booking": group.name}, pluck="name")
		rows = frappe.get_all("Folio", filters={"reservation": ("in", rooms)},
		                      fields=["grand_total", "payments_total", "balance"])
		return (round(sum(f.payments_total for f in rows), 2), round(sum(f.grand_total for f in rows), 2),
		        [f.balance for f in rows if abs(f.balance) >= 0.01])

	def test_the_fee_of_a_groups_room_is_never_to_refund(self):
		def cancel(res):
			api.cancel_reservation(res.name)

		def no_show(res):
			apply_no_show(res, frappe._dict(charge="Full Stay"), frappe._dict(fee="charge"), d(0))

		for how in (cancel, no_show):
			with self.subTest(how.__name__):
				group, main, other, each = self.paid_by_main()
				api.record_advance(main.name, 2 * each, "Cash", reference="UT")
				how(frappe.get_doc("Reservation", other.name))
				self.assertEqual((self.listed(main.name), self.notice(main.name)), (None, None))
				self.assertEqual(self.kept(group)[2], [-each])  # the main room's own nights, paid; the fee is too
				api.check_in(main.name, room=self.rooms[0])
				api.check_out(main.name)  # nothing to collect, nothing to give back
				self.assertIsNone(self.listed(main.name))
				self.assertEqual(self.kept(group), (2 * each, 2 * each, []))
		group, main, other, each = self.paid_by_main(ci=3)
		api.record_advance(main.name, 2 * each, "Cash", reference="UT")
		for res in (main, other):  # the main room first: its money still pays the other's
			api.cancel_reservation(res.name)
			self.assertEqual((self.listed(main.name), self.notice(main.name)), (None, None))
		self.assertEqual(self.kept(group), (2 * each, 2 * each, []))

	def test_what_is_over_in_a_group_is_given_back_once_and_never_asked_again(self):
		for how in ("gateway", "cash"):
			with self.subTest(how):
				group, main, other, each = self.paid_by_main()
				folio = open_folio(main)
				payments.settle_payment_link(folio, f"ut-{how}", 2 * each, reference=f"pay-{how}")
				api.check_in(main.name, room=self.rooms[0])
				post_room_night(frappe.get_doc("Reservation", main.name), d(0))  # the money goes to the group's bill
				api.cancel_reservation(other.name, waive_fee=1)
				row = self.listed(main.name)
				self.assertEqual((row["state"], row["amount"], row["folio"]), ("refund", each, folio))
				self.assertEqual(api.folio_invoice(folio)["at_checkout"], {"due": 0.0, "credit": each})
				if how == "cash":
					api.refund_folio_payment(folio, each, "Cash", "one room less")
					paid = next(p for p in frappe.get_doc("Folio", folio).payments if p.reference == f"pay-{how}")
					self.assertEqual([r["left"] for r in api.folio_invoice(folio)["refundable"]], [each])
					self.assertEqual(frappe.db.count("Folio Payment", {"parent": folio, "refund_of": paid.name}), 1)
				else:
					payments.record_gateway_refund(
						folio, payments.gateway_refund_reference("refund", f"pay-{how}", "1"), each, "Payment Link", "UT")
				self.assertIsNone(self.listed(main.name))
				api.check_out(main.name)
				self.assertEqual(self.kept(group), (each, each, []))

	def test_what_was_paid_on_the_bill_of_a_cancelled_group_is_to_refund(self):
		group, main, _other, each = self.paid_by_main(ci=30)
		bill = open_group_folio(group.name)
		api.add_folio_payment(bill, "Cash", 2 * each)
		self.assertIsNone(self.listed(main.name))
		api.group_cancel(group.name)
		row = self.listed(main.name)
		self.assertEqual((row["state"], row["amount"], row["folio"]), ("refund", 2 * each, bill))
		api.refund_folio_payment(bill, 2 * each, "Cash", "cancelled in time")
		self.assertIsNone(self.listed(main.name))

	def test_a_no_show_with_no_fee_is_to_refund(self):
		res = self.book(ci=0)
		api.record_advance(res.name, self.total(res.name), "Cash", reference="UT")
		apply_no_show(res, frappe._dict(charge="None"), frappe._dict(fee="none"), d(0))
		self.assertEqual((self.listed(res.name)["state"], self.listed(res.name)["amount"]),
		                 ("refund", self.total(res.name)))

	def test_a_company_stay_paid_ahead_owes_nothing_to_anyone(self):
		res = self.book(ci=0, company=_corp("UT HR461 Co"))
		total = self.total(res.name)
		api.record_advance(res.name, total, "Cash", reference="UT")
		api.check_in(res.name, room=self.rooms[0])
		post_remaining_nights(frappe.get_doc("Reservation", res.name))
		pos = checkout.settlement_position(res.name)
		self.assertEqual((pos["owed"], pos["refund_due"], pos["to_city_ledger"]), (0.0, 0.0, []))
		self.assertEqual(float(frappe.db.get_value(
			"Folio", {"reservation": res.name, "folio_type": "Company"}, "payments_total")), total)

	# --- M-4 ------------------------------------------------------------------

	def test_a_refund_is_set_against_the_payments_it_gives_back(self):
		res = self.book()
		api.record_advance(res.name, 300, "Bank Transfer", reference="UT 1")
		api.record_advance(res.name, 200, "Cash", reference="UT 2")
		folio = guest_folio(res.name)
		first, second = (p.name for p in frappe.get_doc("Folio", folio).payments)
		api.refund_folio_payment(folio, 100, "Bank Transfer", "part")
		api.refund_folio_payment(folio, 350, "Cash", "more than one payment")
		back = [(p.refund_of, float(p.amount)) for p in frappe.get_doc("Folio", folio).payments
		        if p.payment_kind == "Refund"]
		self.assertEqual(back, [(first, -100.0), (second, -200.0), (first, -150.0)])
		self.assertEqual(float(frappe.db.get_value("Reservation", res.name, "advance_paid")), 50.0)
		self.assertEqual([r["left"] for r in api.folio_invoice(folio)["refundable"]], [50.0])

