"""Who collects a channel booking, end to end (HR-380).

Channex revisions go through revision_events and _apply_event, as a
webhook delivery does, and the money is read back where the desk reads it:
the stay balance, the deposit, the drawer's notice, the manager's list on
Today, the no-show fee, a channel cancel and the folio refund. Each case is
one way a booking would show paid when it is not, or the reverse, or a
refund would be lost."""

from __future__ import annotations

import json
from unittest.mock import patch

import frappe
from frappe.utils import add_days, flt, getdate, nowdate

from kamra import api, cashier, checkout, ledger, night_audit, no_show, notifications, payments
from kamra import channel_manager as cm
from kamra import channel_payments as cp
from kamra.business_date import get_business_date
from kamra.channels import channex
from kamra.folio import no_show_money, open_folio, open_group_folio, post_remaining_nights
from kamra.group_deposit import deposit_state
from kamra.localization import card_payment_modes, money_text, pack_for
from kamra.tests.audit_fixtures import (AuditTestCase, ensure_user, guest_folio, make_property, make_reservation,
                                        make_room, make_room_type)
from kamra.tests.test_bill_settlement import _corp
from kamra.tests.test_billing_approvals_split import set_setting

PROP = "UT HR380 Cobros"


class ChannelPaymentsFlowTestCase(AuditTestCase):
	properties = (PROP,)

	def setUp(self):
		super().setUp()
		# the hotel's own policy: free until 5 days out, then the first night
		make_property(PROP, free_cancel_days=5, cancellation_fee="First Night",
		              no_show_charge="First Night", waive_no_show_fee_for_ota=1)
		self.currency = frappe.db.get_value("Property", PROP, "currency")
		self.rt = make_room_type(PROP, "H380", base_price=1000)
		self.room = make_room(PROP, self.rt, "380")
		self.room2 = make_room(PROP, self.rt, "381")
		self.conn = frappe.get_doc({"doctype": "Channel Manager Connection", "property": PROP,
			"provider": "AioSell", "active": 1, "external_property_id": "hr380"}).insert(
			ignore_permissions=True)
		frappe.get_doc({"doctype": "Channel Room Mapping", "connection": self.conn.name,
			"room_type": self.rt, "external_room_id": "h380"}).insert(ignore_permissions=True)
		self.agent(20, 16)
		self.today = getdate(nowdate())

	# --- helpers -------------------------------------------------------------

	def agent(self, pct, at_hotel, first=1):
		"""Despegar's commission, and the one of a booking its guest pays at the hotel (`first`: to it, when booking)."""
		if not frappe.db.exists("Travel Agent", "Despegar"):
			frappe.get_doc({"doctype": "Travel Agent", "agent_name": "Despegar"}).insert(ignore_permissions=True)
		frappe.db.set_value("Travel Agent", "Despegar", {
			"agent_type": "OTA", "disabled": 0, "commission_pct": pct, "commission_pct_at_hotel": at_hotel,
			"commission_taken_first": first})

	def book(self, collect, ptype, arrive_in, nights=2, rate=500, penalty_in=None, channel="Booking.com",
	         commission=None):
		"""A revision of the platform's through the channel path; the reservation."""
		ref = "H380-" + frappe.generate_hash(length=8)
		ci = add_days(self.today, arrive_in)
		days = {str(add_days(ci, i)): f"{rate:.2f}" for i in range(nights)}
		penalties = [{"amount": "0.00", "from": f"{self.today}T00:00:00"}]
		if penalty_in is not None:
			penalties.append({"amount": f"{rate * nights:.2f}",
			                  "from": f"{add_days(self.today, penalty_in)}T03:00:00"})
		rev = {"id": "rev-" + ref, "ota_reservation_code": ref, "ota_name": channel,
			"status": "new", "amount": f"{rate * nights:.2f}", "currency": self.currency,
			"payment_collect": collect, "payment_type": ptype, "ota_commission": commission,
			"customer": {"name": "UT", "surname": "Cobro"},
			"rooms": [{"checkin_date": str(ci), "checkout_date": str(add_days(ci, nights)),
			           "room_type_id": "h380", "rate_plan_id": "rp", "amount": f"{rate * nights:.2f}",
			           "days": days, "occupancy": {"adults": 2, "children": 0},
			           "meta": {"cancel_penalties": penalties}}]}
		for e in channex.revision_events(rev):
			out = cm._apply_event(self.conn, e)
			self.assertEqual(out["result"], "booked", out)
		return frappe.get_doc("Reservation", {"property": PROP, "ota_ref": ref})

	def advance_then_platform(self, res, amount, mode, reference):
		"""An advance taken while the hotel collected the booking, which the platform collects since (HR-496)."""
		frappe.db.set_value("Reservation", res.name, "ota_collect", "Hotel", update_modified=False)
		api.record_advance(res.name, amount, mode, reference=reference)
		was = frappe.get_doc("Reservation", res.name)
		frappe.db.set_value("Reservation", res.name, "ota_collect", "OTA", update_modified=False)
		cp.collector_changed(frappe.get_doc("Reservation", res.name), was)  # as saving it does

	def cancel(self, res, fee=None, **rev):
		if fee is not None:  # as in Channex's "Booking Cancellation" example
			rev["services"] = [{"name": "Cancellation Fee", "type": "Cancellation Fee", "nights": 0, "persons": 0,
			                    "price_mode": "Per stay", "price_per_unit": fee, "service_rph": None, "total_price": fee}]
		(e,) = channex.revision_events({"id": "cxl-" + res.ota_ref, "status": "cancelled", "currency": self.currency,
		                                "ota_reservation_code": res.ota_ref, "ota_name": "Booking.com", **rev})
		cm._apply_event(self.conn, e)
		return frappe.get_doc("Reservation", res.name)

	def collection(self, name):
		res = frappe.get_doc("Reservation", name)
		return cp.collection(res, api._stay_balance(name))

	def listed(self, name):
		return next((r for r in cp.to_collect(PROP)["rows"] if r["name"] == name), None)

	def vouchers(self):
		return frappe.db.count("Discount Voucher", {"property": PROP})

	def deposit_net(self, folio):
		return float(frappe.db.sql(
			"SELECT COALESCE(SUM(credit - debit), 0) FROM `tabFolio Ledger Entry` "
			"WHERE folio = %s AND ledger = 'Deposit'", folio)[0][0])

	# --- a. the platform collected -------------------------------------------

	def test_a_platform_collected_booking_is_paid_and_not_listed(self):
		res = self.book("ota", "bank_transfer", 30)
		self.assertEqual((res.ota_collect, res.is_pay_at_hotel), ("OTA", 0))
		self.assertIsNone(res.ota_charge_from)
		money = api._stay_balance(res.name)
		self.assertEqual((money["paid"], money["due"], money["source"]), (1000.0, 0.0, "ota"))
		self.assertEqual(api._deposit_state(res)["due"], 0)
		self.assertEqual(self.collection(res.name)["state"], "ota_paid")
		self.assertIsNone(self.listed(res.name))

	# --- b. the hotel collects, at once (D-HR-95) ----------------------------

	def test_b_a_hotel_collected_booking_is_due_from_the_day_it_came_in(self):
		res = self.book("property", "credit_card", 30, penalty_in=25)
		self.assertEqual((res.ota_collect, res.is_pay_at_hotel), ("Hotel", 1))
		self.assertEqual(getdate(res.ota_charge_from), cp._local_today(PROP))
		self.assertEqual(
			getdate(res.ota_free_cancel_until),
			cp.free_cancel_until_of(f"{add_days(self.today, 25)}T03:00:00", res.check_in_date, 5,
			                        cp._local_today(PROP), cp._property_tz(PROP)))
		self.assertEqual(api._stay_balance(res.name)["due"], 1000.0)
		self.assertEqual(self.collection(res.name)["state"], "to_collect")
		self.assertEqual(self.listed(res.name)["state"], "now")
		api.record_advance(res.name, 1000, "Card", reference="UT HR380")
		self.assertEqual(self.collection(res.name)["state"], "collected")
		self.assertIsNone(self.listed(res.name))

	# --- c. the platform's payment on the folio at check-in (R5) ---------------

	def tills_on(self):
		set_setting(PROP, "use_cashier_tills", 1)

	def ota_lines(self, name):
		return frappe.get_all("Folio Payment", filters={"parent": guest_folio(name), "mode": "OTA Prepaid"},
		                      fields=["name", "amount", "payment_kind", "reference"])

	def test_c_check_in_posts_the_platform_payment_without_a_till(self):
		self.tills_on()
		res = self.book("ota", "bank_transfer", 0)
		self.advance_then_platform(res, 100, "Cash", "UT HR380")
		# the night auditor checks in: Reservation check_in_out, no Folio bill, no till open
		night = ensure_user("ut.hr380.night@test.local", ["Night Auditor"])
		self.assertFalse(frappe.db.exists("Cashier Session", {"property": PROP, "user": night, "status": "Open"}))
		till_rows = frappe.db.count("Cashier Transaction", {"property": PROP})
		frappe.set_user(night)  # nosemgrep: frappe-setuser -- the role under test
		api.check_in(res.name, room=self.room)
		frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- back to the fixture user
		# c1: in, with one OTA Prepaid line for the total less the advance
		self.assertEqual(frappe.db.get_value("Reservation", res.name, "status"), "Checked In")
		folio = guest_folio(res.name)
		lines = self.ota_lines(res.name)
		self.assertEqual([(r.amount, r.payment_kind) for r in lines], [(900.0, "Payment")])
		self.assertEqual(lines[0].reference, f"Booking.com {res.ota_ref}")
		# no till saw it: no money came into a drawer
		self.assertEqual(frappe.db.count("Cashier Transaction", {"property": PROP}), till_rows)
		self.assertFalse(frappe.db.exists("Cashier Transaction", {"folio": folio, "mode": "OTA Prepaid"}))
		guest = frappe.get_all("Folio Ledger Entry", fields=["credit", "debit"],
		                       filters={"folio": folio, "ledger": "Guest", "source_doctype": "Folio Payment",
		                                "source_name": lines[0].name})
		self.assertEqual([(float(e.credit), float(e.debit)) for e in guest], [(900.0, 0.0)])
		self.assertNotIn(folio, [f["folio"] for f in ledger.folio_reconciliation(PROP, limit=500)["folios"]])
		# c2: a second post finds it by its key
		res.reload()
		self.assertEqual(cp.post_platform_payment(res), lines[0].name)
		self.assertEqual(len(self.ota_lines(res.name)), 1)
		# c3: the nights posted, the guest owes nothing at check-out and is owed nothing
		self.assertEqual(post_remaining_nights(res), 2)
		self.assertAlmostEqual(float(frappe.db.get_value("Folio", folio, "grand_total")),
		                       float(res.amount_after_tax), delta=0.01)
		pos = checkout.settlement_position(res.name)
		self.assertEqual((pos["owed"], pos["refund_due"]), (0.0, 0.0))

	def test_c3b_the_tax_the_platform_did_not_take_is_paid_here_once(self):
		# the guest's document added 100 of tax to the 1000 the platform sold
		res = self.book("ota", "bank_transfer", 0)
		for row in res.night_rates:
			frappe.db.set_value("Reservation Night Rate", row.name, "gst_rate", 10)
		frappe.db.set_value("Reservation", res.name, {"amount_before_tax": 1000, "tax_amount": 100,
		                                              "amount_after_tax": 1100})
		self.assertEqual(api.stay_account(res.name), {"total": 1100.0, "paid": 1000.0, "due": 100.0})
		api.record_advance(res.name, 100, "Cash", reference="UT HR448")
		self.assertEqual(api.stay_due(res.name), 0.0)
		api.check_in(res.name, room=self.room)
		self.assertEqual([r.amount for r in self.ota_lines(res.name)], [1000.0])
		self.assertEqual(api.stay_due(res.name), 0.0)

	def test_c3c_an_extra_paid_before_arrival_is_not_owed_again(self):
		res = self.book("ota", "bank_transfer", 0)
		folio = open_folio(res)
		api.add_folio_charge(folio, "Misc", "Airport transfer", 40)
		extra = round(float(frappe.db.get_value("Folio", folio, "grand_total")), 2)
		self.assertEqual(api._stay_balance(res.name)["due"], extra)
		api.record_advance(res.name, extra, "Cash", reference="UT HR461")
		self.assertEqual((api.stay_due(res.name), self.listed(res.name)), (0.0, None))
		api.check_in(res.name, room=self.room)
		post_remaining_nights(frappe.get_doc("Reservation", res.name))
		pos = checkout.settlement_position(res.name)
		self.assertEqual((pos["owed"], pos["refund_due"]), (0.0, 0.0))

	def test_c3d_before_arrival_what_the_platform_took_is_what_is_paid(self):
		res = self.book("ota", "bank_transfer", 10)
		for row in res.night_rates:
			frappe.db.set_value("Reservation Night Rate", row.name, "gst_rate", 10)
		frappe.db.set_value("Reservation", res.name, {"amount_before_tax": 1000, "tax_amount": 100,
		                                              "amount_after_tax": 1100})
		money = api.reservation_detail(res.name)["money"]
		self.assertEqual((money["total"], money["paid"], money["due"]), (1100.0, 1000.0, 100.0))

	def test_c3d2_an_advance_for_the_platform_money_is_counted_once(self):
		# the platform's money also taken down here as an advance (RES-2026-00004): paid once, not twice
		res = self.book("ota", "bank_transfer", 0)
		total = round(float(res.amount_after_tax), 2)
		self.advance_then_platform(res, total, "Card", "UT HR lote43")
		money = api.reservation_detail(res.name)["money"]
		self.assertEqual((money["total"], money["paid"], money["due"]), (total, total, 0.0))
		api.check_in(res.name, room=self.room)
		self.assertEqual(self.ota_lines(res.name), [])
		self.assertEqual(api.stay_due(res.name), 0.0)

	def test_c3f_the_hotel_never_takes_an_advance_for_what_the_platform_collects(self):  # HR-496
		res = self.book("ota", "bank_transfer", 0)
		folio = open_folio(res)
		self.assertFalse(api._deposit_state(res)["can_take"])
		for take in (lambda: api.record_advance(res.name, 200, "Cash", reference="UT HR496"),
		             lambda: api.add_folio_payment(folio, "Cash", 200, kind="Advance")):
			self.assertRaisesRegex(frappe.ValidationError, "already collects this booking", take)
		self.assertEqual(frappe.db.count("Folio Payment", {"parent": folio}), 0)
		self.assertEqual(float(frappe.db.get_value("Reservation", res.name, "advance_paid")), 0.0)
		# what is owed at the hotel is taken, to the cent, also in another currency; and nothing over it
		for row in res.night_rates:
			frappe.db.set_value("Reservation Night Rate", row.name, "gst_rate", 10)
		frappe.db.set_value("Reservation", res.name, {"amount_before_tax": 1000, "tax_amount": 100,
		                                              "amount_after_tax": 1100})
		self.assertTrue(api._deposit_state(frappe.get_doc("Reservation", res.name))["can_take"])
		self.assertRaises(frappe.ValidationError, api.record_advance, res.name, 101, "Cash")
		api.record_advance(res.name, 60, "Cash", reference="UT HR496")
		frappe.get_doc({"doctype": "Exchange Rate", "property": PROP, "currency": "USD", "buy_rate": 39.97,
		                "sell_rate": 39.97, "rate_date": get_business_date(PROP)}).insert(ignore_permissions=True)
		asked = ledger.home_to_fx(40, 39.97)  # what the screens ask for: it rounds up
		self.assertGreater(ledger.fx_to_home(asked, 39.97), 40.05)
		api.record_advance(res.name, asked, "Cash", reference="UT HR496", currency="USD")
		self.assertEqual(api.stay_due(res.name), 0.0)
		self.assertRaises(frappe.ValidationError, api.record_advance, res.name, 1, "Cash")

	def test_c3g_in_a_group_a_platform_room_never_takes_what_another_owes(self):  # HR-496
		for collect, ptype, owed, day in (("property", "credit_card", 1000, 10), ("ota", "bank_transfer", 0, 20)):
			with self.subTest(collect):
				rooms = [self.book("ota", "bank_transfer", day), self.book(collect, ptype, day)]
				group = frappe.get_doc({"doctype": "Group Booking", "property": PROP, "group_name": "UT HR496",
				                        "status": "Confirmed"})
				group.insert(ignore_permissions=True, ignore_mandatory=True)
				for r in rooms:
					frappe.db.set_value("Reservation", r.name, "group_booking", group.name)
				self.assertFalse(api._deposit_state(frappe.get_doc("Reservation", rooms[0].name))["can_take"])
				# the desk is told where to take the other's
				self.assertRaisesRegex(frappe.ValidationError, "on that room's booking",
				                       api.record_advance, rooms[0].name, 50, "Cash")
				if owed:
					api.record_advance(rooms[1].name, owed, "Cash", reference="UT HR496")
				self.assertEqual([api.stay_due(r.name) for r in rooms], [0.0, 0.0])
				# the platform's money pays its own room, whole: nothing taken here stood in for it
				self.assertEqual(cp._platform_line(frappe.get_doc("Reservation", rooms[0].name)), 1000.0)

	def test_c3j_a_room_whose_main_room_a_platform_collects_says_what_it_owes(self):  # HR-497
		main, other = self.book("ota", "bank_transfer", 10), self.book("property", "credit_card", 10)
		group = frappe.get_doc({"doctype": "Group Booking", "property": PROP, "group_name": "UT HR497", "status": "Confirmed",
		                        "master_reservation": main.name, "master_pays": "Room only"})
		group.insert(ignore_permissions=True, ignore_mandatory=True)
		for r in (main, other):
			frappe.db.set_value("Reservation", r.name, "group_booking", group.name)
		said = lambda: [(m["paid"], m["due"], m.get("covered", 0)) for m in (api._stay_balance(r.name) for r in (main, other))]
		# the main room takes nothing here of the other's: the other, which does, says it
		self.assertEqual(said(), [(1000.0, 0.0, 0), (0.0, 1000.0, 0)])
		self.assertEqual(self.collection(other.name)["state"], "to_collect")
		api.record_advance(other.name, 1000, "Cash", reference="UT HR497")
		self.assertEqual(said(), [(1000.0, 0.0, 0), (1000.0, 0.0, 0)])
		self.assertEqual(self.collection(other.name)["state"], "collected")

	def test_c3h_an_extra_chosen_at_booking_is_taken_before_its_bill_opens(self):  # HR-496
		extra = frappe.get_doc({"doctype": "Experience", "property": PROP, "experience_name": "UT Traslado",
		                        "price": 300}).insert(ignore_permissions=True)
		extra.db_set("gst_rate", 10)
		name = api.create_booking(PROP, self.rt, str(self.today), str(add_days(self.today, 2)), "UT Airbnb",
		                          booked_via="Airbnb", ota_ref="UT496", ota_total=1000,
		                          addons=[{"experience": extra.name}])["reservation"]
		self.assertFalse(frappe.db.exists("Folio", {"reservation": name}))
		self.assertTrue(api._deposit_state(frappe.get_doc("Reservation", name))["can_take"])
		self.assertRaises(frappe.ValidationError, api.record_advance, name, 331, "Cash")
		api.record_advance(name, 330, "Cash", reference="UT HR496")
		self.assertRaises(frappe.ValidationError, api.record_advance, name, 1, "Cash")  # posted: counted once
		api.check_in(name, room=self.room)
		self.assertEqual([r.amount for r in self.ota_lines(name)], [1000.0])
		self.assertEqual(api.stay_due(name), 0.0)

	def test_c3i_a_dinner_paid_on_the_group_s_bill_does_not_pay_its_rooms(self):  # HR-496
		mine, other = self.book("ota", "bank_transfer", 10), self.book("property", "credit_card", 10)
		group = frappe.get_doc({"doctype": "Group Booking", "property": PROP, "group_name": "UT HR496 cena",
		                        "status": "Confirmed"})
		group.insert(ignore_permissions=True, ignore_mandatory=True)
		for r in (mine, other):
			frappe.db.set_value("Reservation", r.name, "group_booking", group.name)
		bill = open_group_folio(group.name)
		api.add_folio_charge(bill, "Misc", "Cena", 500)
		api.add_folio_payment(bill, "Cash", float(frappe.db.get_value("Folio", bill, "grand_total")))
		self.assertEqual(api.stay_due(other.name), 1000.0)
		self.assertRaises(frappe.ValidationError, api.record_advance, mine.name, 1000, "Cash")
		api.record_advance(other.name, 1000, "Cash", reference="UT HR496")
		self.assertEqual((api.stay_due(mine.name), api.stay_due(other.name)), (0.0, 0.0))

	def test_m19_the_desk_is_told_when_what_was_owed_here_goes_down_after_it_was_paid(self):  # HR-496
		def bells(name):
			return [x for x in frappe.get_all("Kamra Notification", filters={"reference_name": name}, pluck="subject",
			                                  order_by="creation asc, name asc") if "too much" in x]

		def extra(res, amount):
			folio = open_folio(res)
			api.add_folio_charge(folio, "Misc", "Traslado", amount)
			api.record_advance(res.name, amount, "Cash", reference="UT HR496")
			return folio, frappe.get_doc("Folio", folio).charges[-1].name

		def said(res, *amounts):
			got = bells(res.name)
			self.assertEqual(len(got), len(amounts), got)
			for bell, amount in zip(got, amounts, strict=True):
				self.assertIn(f"has taken {money_text(PROP, amount)} too much", bell)
			# told, never a debt: and it is the guest's, listed till it is given back (92C)
			row = self.listed(res.name)
			self.assertEqual((row["state"], row["amount"]) if row else None, ("refund", amounts[-1]) if amounts else None)

		# an extra paid and then voided: once; given back, a new one rings again; the same one made cheaper, the rest
		res = self.book("ota", "bank_transfer", 10)
		folio, row = extra(res, 200)
		said(res)
		api.void_folio_charge(folio, row, "UT no va")
		said(res, 200)
		frappe.get_doc("Reservation", res.name).save(ignore_permissions=True)
		said(res, 200)
		api.refund_folio_payment(folio, amount=200, mode="Cash", reason="UT traslado anulado")
		folio, row = extra(res, 120)
		api.correct_folio_charge(folio, row, reason="UT otro precio", amount=50)
		said(res, 200, 70)
		# the tax of a document, taken off when it is put right
		res = self.book("ota", "bank_transfer", 20)
		res.db_set({"amount_after_tax": 1100}, update_modified=False)
		api.record_advance(res.name, 100, "Cash", reference="UT HR496")
		res = frappe.get_doc("Reservation", res.name)
		res.amount_after_tax = 1000
		res.save(ignore_permissions=True)
		said(res, 100)
		# a link that is paid late, after the platform started to collect
		res = self.book("property", "credit_card", 30)
		folio = open_folio(res)
		self.modify(res, 2, 500)
		payments.settle_payment_link(folio, "ut_late", 1000, reference="ut_pay")
		payments.settle_payment_link(folio, "ut_late", 1000, reference="ut_pay")
		said(res, 1000)
		# one the hotel collects shows it as money to give back: no bell
		res = self.book("property", "credit_card", 40)
		folio = open_folio(res)
		api.add_folio_charge(folio, "Misc", "Traslado", 200)
		api.record_advance(res.name, 1200, "Cash", reference="UT HR496")
		api.void_folio_charge(folio, frappe.get_doc("Folio", folio).charges[-1].name, "UT no va")
		self.assertEqual(bells(res.name), [])

	def test_m19b_whoever_took_the_extra_off_is_told_too(self):  # HR lote 45, L45-7: alone on the shift, nobody else sees it
		res = self.book("ota", "bank_transfer", 10)
		folio = open_folio(res)
		api.add_folio_charge(folio, "Misc", "Traslado", 61)
		api.record_advance(res.name, 61, "Cash", reference="UT L45-7")
		row = frappe.get_doc("Folio", folio).charges[-1].name
		desk = ensure_user("ut.l457.desk@test.local", ["Front Desk"])
		frappe.set_user(desk)  # nosemgrep: frappe-setuser -- the role under test
		try:
			api.void_folio_charge(folio, row, "UT no va")
			notifications.record(PROP, "front-desk", "UT one's own action", name=res.name)
			mine = [x["subject"] for x in notifications.bell(PROP, limit=100)["items"] if res.name in x["subject"]
			        or x["subject"].startswith("UT")]
		finally:
			frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- back to the fixture user
		self.assertEqual(len(mine), 1, mine)  # the rest of one's own actions stay out
		self.assertIn(f"has taken {money_text(PROP, 61)} too much", mine[0])

	def test_m18_the_desk_is_told_when_the_platform_starts_to_collect_a_paid_booking(self):  # HR-496
		def bells(name):
			return [x for x in frappe.get_all("Kamra Notification", filters={"reference_name": name}, pluck="subject")
			        if "now collects this booking" in x]
		for arrived in (False, True):
			with self.subTest(arrived=arrived):
				res = self.book("property", "credit_card", 0)
				api.record_advance(res.name, 200, "Cash", reference="UT HR496")
				if arrived:
					api.check_in(res.name, room=self.room)
				self.modify(res, 2, 500)
				self.modify(frappe.get_doc("Reservation", res.name), 2, 500)
				(bell,) = bells(res.name)  # once
				self.assertIn(money_text(PROP, 200), bell)
				self.assertEqual("before check-in" in bell, not arrived)
				self.assertEqual(float(frappe.db.get_value("Reservation", res.name, "advance_paid")), 200.0)
				self.assertIsNone(self.listed(res.name))  # told, never a debt
		# nothing taken: no bell; and the link for the old amount is annulled though the total is the same
		res = self.book("property", "credit_card", 10)
		frappe.get_doc({"doctype": "Payment Gateway Settings", "property": PROP, "gateway": "Razorpay", "enabled": 1,
		                "test_mode": 1}).insert(ignore_permissions=True)
		api.deposit_payment_link(res.name, 1000)
		self.assertEqual(len(api._open_stay_links(res.name)), 1)
		self.modify(res, 2, 500)
		self.assertEqual((api._open_stay_links(res.name), bells(res.name)), ([], []))

	def test_m18e_an_extra_guest_paid_here_is_not_asked_again_when_the_platform_collects(self):  # HR-504
		frappe.db.set_value("Room Type", self.rt, "max_extra_beds", 1)
		frappe.clear_document_cache("Room Type", self.rt)
		res = self.book("property", "credit_card", 0)
		res.update({"over_capacity_guests": 1, "over_capacity_charge": 100, "over_capacity_reason": "UT"})
		res.save(ignore_permissions=True)
		extra = round(sum(sum(res._night_money(r)) for r in res.stay_night_rows()) - 1000, 2)
		self.assertGreaterEqual(extra, 200)
		self.assertEqual(api._stay_balance(res.name)["due"], 1000 + extra)
		api.record_advance(res.name, extra, "Cash", reference="UT HR504")
		self.modify(res, 2, 500)  # the platform's sale: it collects its 1000, which never had the extra guest
		self.assertEqual(float(frappe.db.get_value("Reservation", res.name, "amount_after_tax")), 1000.0)
		money = api._stay_balance(res.name)
		self.assertEqual((money["total"], money["paid"], money["due"]), (1000 + extra, 1000 + extra, 0.0))
		self.assertEqual(deposit_state(frappe.get_doc("Reservation", res.name))["due"], 0.0)
		api.check_in(res.name, room=self.room)
		self.assertEqual([r.amount for r in self.ota_lines(res.name)], [1000.0])
		self.assertEqual(api._stay_balance(res.name)["due"], 0.0)
		post_remaining_nights(frappe.get_doc("Reservation", res.name))
		self.settles_even(res.name)

	def test_m18f_what_its_bill_charges_beyond_a_paid_total_is_listed_to_collect(self):  # HR-504
		# paid its whole total, then an extra guest is agreed: it owes that, as its page and Today say, but the list
		# looked only at the total against what was paid
		frappe.db.set_value("Room Type", self.rt, "max_extra_beds", 1)
		frappe.clear_document_cache("Room Type", self.rt)
		res = self.book("property", "credit_card", 30)
		api.record_advance(res.name, 1000, "Cash", reference="UT HR504 lista")
		self.assertIsNone(self.listed(res.name))
		res.reload().update({"over_capacity_guests": 1, "over_capacity_charge": 100, "over_capacity_reason": "UT"})
		res.save(ignore_permissions=True)
		due = api._stay_balance(res.name)["due"]
		self.assertGreaterEqual(due, 200)
		self.assertEqual(self.listed(res.name)["amount"], due)

	def test_c3e_one_not_collected_stays_listed_with_the_guest_in_house(self):
		for ptype, collect in (("credit_card", "property"), ("credit_card", "ota")):
			with self.subTest(collect):
				res = self.book(collect, ptype, 0)
				total = round(float(res.amount_after_tax), 2)
				api.check_in(res.name, room=self.room if collect == "property" else self.room2)
				row = self.listed(res.name)
				self.assertEqual((row["state"], row["amount"], row["collector"]), ("in_house", total, res.ota_collect))
				self.assertEqual(self.collection(res.name)["state"], "to_collect")
				codes = [n["code"] for n in api.checkout_context(res.name)["notices"]]
				self.assertEqual("virtual_card" in codes, collect == "ota")
				# the platform's card carries its mark, as the desk records it (HR-461g 2i-b)
				api.add_folio_payment(guest_folio(res.name), "Card", total, reference="UT HR461",
				                      **({"idempotency_key": f"{cp.VIRTUAL_CARD_KEY}ut:{res.name}"} if collect == "ota" else {}))
				self.assertIsNone(self.listed(res.name))
				self.assertEqual(self.collection(res.name)["state"], "collected")

	def test_c3k_despegar_collects_unless_it_says_so_and_no_link_asks_the_guest_for_it(self):  # HR-507a
		frappe.get_doc({"doctype": "Payment Gateway Settings", "property": PROP, "gateway": "Razorpay", "enabled": 1,
		                "test_mode": 1}).insert(ignore_permissions=True)
		res = self.book(None, None, 0, rate=400, channel="Despegar")  # it sends its card's part of 1000
		self.assertEqual((res.channel, res.ota_collect, res.is_pay_at_hotel), ("Despegar", "Virtual card", 0))
		row = self.listed(res.name)
		self.assertEqual((row["collector"], row["amount"]), ("Virtual card", 800.0))
		self.assertEqual(getdate(res.ota_charge_from), getdate(res.check_in_date))
		self.modify(res, 2, 400, collect=None, ptype=None, channel="Despegar")
		res.reload()
		self.assertEqual((res.ota_collect, res.is_pay_at_hotel), ("Virtual card", 0))
		# the guest paid Despegar: no link asks them for it, with the amount typed or not
		folio = open_folio(res)
		for link, name in ((api.deposit_payment_link, res.name), (api.folio_payment_link, folio)):
			with self.subTest(link=link.__name__):
				self.assertRaisesRegex(frappe.ValidationError, "to the virtual card", link, name, 1000)
				self.assertRaises(frappe.ValidationError, link, name)
		# an extra is the guest's own
		api.add_folio_charge(folio, "Misc", "Airport transfer", 30)
		extra = round(float(frappe.db.get_value("Folio", folio, "grand_total")), 2)
		self.assertEqual(api.deposit_payment_link(res.name, extra)["amount"], extra)
		self.assertEqual(api.folio_payment_link(folio)["amount"], extra)
		self.assertRaisesRegex(frappe.ValidationError, "to the virtual card", api.folio_payment_link, folio, extra + 1)
		# once the card is charged, what is left is still the guest's
		api.add_folio_payment(folio, "Card", 800, reference="UT HR507", kind="Advance",
		                      idempotency_key=f"{cp.VIRTUAL_CARD_KEY}ut:{res.name}")
		self.assertEqual(api.folio_payment_link(folio, extra)["amount"], extra)
		# and so is the tax the guest's document added to what Despegar sold
		res = self.book(None, None, 10, rate=400, channel="Despegar")
		frappe.db.set_value("Reservation", res.name, {"amount_before_tax": 1000, "tax_amount": 100,
		                                              "amount_after_tax": 1100})
		folio = open_folio(res)
		self.assertEqual(api.folio_payment_link(folio)["amount"], 100.0)
		self.assertEqual(api.deposit_payment_link(res.name, 100)["amount"], 100.0)
		self.assertRaisesRegex(frappe.ValidationError, "to the virtual card", api.deposit_payment_link, res.name, 1100)

	def test_c4_a_hotel_collected_check_in_leaves_no_platform_line(self):
		self.tills_on()
		res = self.book("property", "credit_card", 0)
		desk = ensure_user("ut.hr380.desk@test.local", ["Front Desk"])
		frappe.set_user(desk)  # nosemgrep: frappe-setuser -- the role under test
		cashier.open_session(PROP, 0)
		api.check_in(res.name, room=self.room2)
		frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- back to the fixture user
		self.assertEqual(frappe.db.get_value("Reservation", res.name, "status"), "Checked In")
		self.assertEqual(self.ota_lines(res.name), [])
		self.assertIsNone(cp.post_platform_payment(frappe.get_doc("Reservation", res.name)))

	# --- c5/c6. undoing the check-in of a booking the platform collected -------

	def same_day(self, name):
		"""The blocker wants the check-in on the business date (as test_reverse_check_in does)."""
		from kamra.business_date import get_business_date
		bd = str(get_business_date(PROP))
		at = frappe.db.get_value("Reservation", name, "checked_in_at")
		if not at or str(getdate(at)) != bd:
			frappe.db.set_value("Reservation", name, "checked_in_at", f"{bd} 10:00:00")

	def guest_entries(self, folio, row):
		return frappe.get_all("Folio Ledger Entry", fields=["name", "credit", "debit", "reversal_of"],
		                      filters={"folio": folio, "ledger": "Guest", "source_doctype": "Folio Payment",
		                               "source_name": row})

	def guest_net(self, folio):
		return round(float(frappe.db.sql(
			"""SELECT COALESCE(SUM(debit - credit), 0) FROM `tabFolio Ledger Entry`
			   WHERE folio = %s AND ledger = 'Guest'""", folio)[0][0] or 0), 2)

	def unreconciled(self):
		return [f["folio"] for f in ledger.folio_reconciliation(PROP, limit=500)["folios"]]

	def test_c5_undo_and_redo_the_check_in_of_a_platform_collected_booking(self):
		res = self.book("ota", "bank_transfer", 0)
		amount = round(float(res.amount_after_tax), 2)
		# 1. in, with its OTA Prepaid line, and the undo is offered
		api.check_in(res.name, room=self.room)
		self.same_day(res.name)
		folio = guest_folio(res.name)
		first = self.ota_lines(res.name)
		self.assertEqual([(r.amount, r.payment_kind) for r in first], [(amount, "Payment")])
		self.assertIsNone(api._reverse_check_in_blocker(frappe.get_doc("Reservation", res.name)))
		# 2. undone: the line is off the bill and its credit is offset on the Guest ledger
		api.reverse_check_in(res.name, "Wrong guest")
		self.assertEqual(frappe.db.get_value("Reservation", res.name, "status"), "Confirmed")
		self.assertEqual(self.ota_lines(res.name), [])
		entries = self.guest_entries(folio, first[0].name)
		self.assertEqual(sorted(((float(e.credit), float(e.debit)) for e in entries), reverse=True),
		                 [(amount, 0.0), (0.0, amount)])
		credit = next(e for e in entries if float(e.credit))
		debit = next(e for e in entries if float(e.debit))
		self.assertFalse(credit.reversal_of)
		self.assertEqual(debit.reversal_of, credit.name)
		self.assertEqual(float(frappe.db.get_value("Folio", folio, "balance")), 0.0)
		self.assertNotIn(folio, self.unreconciled())
		self.assertTrue(frappe.db.exists("Agent Action Log", {
			"action_type": "payment_reversed", "reference_doctype": "Folio", "reference_name": folio}))
		# 3. in again: the line comes back once, a new one
		frappe.db.set_value("Room", self.room, "housekeeping_status", "Clean")
		api.check_in(res.name, room=self.room)
		folios = frappe.get_all("Folio", filters={"reservation": res.name}, pluck="name")
		lines = frappe.get_all("Folio Payment", filters={"parent": ("in", folios), "mode": "OTA Prepaid"},
		                       fields=["name", "parent", "amount"])
		self.assertEqual([r.amount for r in lines], [amount])
		self.assertNotEqual(lines[0].name, first[0].name)
		self.assertEqual([(float(e.credit), float(e.debit)) for e in self.guest_entries(lines[0].parent,
		                                                                               lines[0].name)],
		                 [(amount, 0.0)])
		self.assertEqual(self.guest_net(lines[0].parent), -amount)
		self.assertEqual(float(frappe.db.get_value("Folio", lines[0].parent, "balance")), -amount)
		self.assertNotIn(lines[0].parent, self.unreconciled())

	def test_c6_another_payment_still_blocks_the_undo(self):
		res = self.book("ota", "bank_transfer", 0)
		api.check_in(res.name, room=self.room)
		self.same_day(res.name)
		api.add_folio_payment(guest_folio(res.name), "Cash", 100, reference="UT HR380")
		with self.assertRaisesRegex(frappe.ValidationError, "charge or payment is on the bill"):
			api.reverse_check_in(res.name, "Wrong guest")
		self.assertEqual(frappe.db.get_value("Reservation", res.name, "status"), "Checked In")
		self.assertEqual([r.payment_kind for r in self.ota_lines(res.name)], ["Payment"])

	# --- m. a channel modification with the guest in house ---------------------

	def test_m18b_a_link_for_what_the_platform_now_collects_is_annulled_with_the_same_total(self):  # HR-507a
		frappe.get_doc({"doctype": "Payment Gateway Settings", "property": PROP, "gateway": "Razorpay", "enabled": 1,
		                "test_mode": 1}).insert(ignore_permissions=True)

		def bells(name, words):
			return [x for x in frappe.get_all("Kamra Notification", filters={"reference_name": name}, pluck="subject")
			        if words in x]
		for i, (channel, collect, ptype) in enumerate((("Despegar", None, None), ("Booking.com", "ota", "credit_card"),
		                                               ("Booking.com", "ota", "bank_transfer"))):
			with self.subTest(channel=channel, ptype=ptype):
				# 1000 each time: Despegar sends it without its commission, the guest's 16% or the card's 20%
				whole = 840 if channel == "Despegar" else 1000

				def sold(days):
					return self.book("property", "credit_card", 10 + 10 * i + days, rate=whole / 2, channel=channel)

				def collects(res):
					self.modify(res, 2, 400 if channel == "Despegar" else 500, collect=collect, ptype=ptype, channel=channel)
				# the whole stay was asked of the guest: they paid it there
				res = sold(0)
				api.deposit_payment_link(res.name, whole)
				collects(res)
				self.assertEqual(api._open_stay_links(res.name), [])
				(bell,) = bells(res.name, "annulled")
				self.assertIn("already collects this booking", bell)
				self.assertNotIn("send a new link", bell)
				# paid at that very moment: told once, nothing done with the money
				folio = open_folio(frappe.get_doc("Reservation", res.name))
				for _ in range(2):
					payments.settle_payment_link(folio, "ut_late", whole, reference=f"ut_pay{i}")
				self.assertEqual(len(bells(res.name, f"has taken {money_text(PROP, whole)} too much")), 1)
				# only an extra was asked: that is still the guest's
				res = sold(3)
				folio = open_folio(res)
				for extra in (30, 20):
					api.add_folio_charge(folio, "Misc", "Airport transfer", extra)
				api.folio_payment_link(folio, 30)
				collects(res)
				self.assertEqual([x["amount"] for x in api._open_stay_links(res.name)], [30.0])
				self.assertEqual(bells(res.name, "annulled"), [])
				# the hotel had already taken it
				res = sold(6)
				api.record_advance(res.name, whole, "Cash", reference="UT HR507")
				collects(res)
				collects(frappe.get_doc("Reservation", res.name))
				self.assertEqual(len(bells(res.name, f"had already taken {money_text(PROP, whole)}")), 1)
				self.assertEqual(bells(res.name, "too much"), [])

	def test_m18c_the_virtual_card_s_own_money_is_never_told_as_too_much(self):  # HR-507a
		res = self.book("ota", "credit_card", 10)
		api.add_folio_payment(open_folio(res), "Card", 1000, reference="UT HR507", kind="Advance",
		                      idempotency_key=f"{cp.VIRTUAL_CARD_KEY}ut:{res.name}")
		self.modify(res, 2, 500, ptype="credit_card")
		self.assertFalse([x for x in frappe.get_all("Kamra Notification", filters={"reference_name": res.name},
		                                            pluck="subject") if "taken" in x])

	def modify(self, res, nights, rate, rev_id=None, collect="ota", ptype="bank_transfer", channel="Booking.com",
	           commission=None):
		"""The booking's revision again, modified on the channel: same arrival, new length; the revision id."""
		ref = res.ota_ref
		ci = getdate(res.check_in_date)
		rev_id = rev_id or "rev-" + frappe.generate_hash(length=8)
		days = {str(add_days(ci, i)): f"{rate:.2f}" for i in range(nights)}
		rev = {"id": rev_id, "ota_reservation_code": ref, "ota_name": channel,
			"status": "modified", "amount": f"{rate * nights:.2f}", "currency": self.currency,
			"payment_collect": collect, "payment_type": ptype, "ota_commission": commission,
			"customer": {"name": "UT", "surname": "Cobro"},
			"rooms": [{"checkin_date": str(ci), "checkout_date": str(add_days(ci, nights)),
			           "room_type_id": "h380", "rate_plan_id": "rp", "amount": f"{rate * nights:.2f}",
			           "days": days, "occupancy": {"adults": 2, "children": 0},
			           "meta": {"cancel_penalties": [{"amount": "0.00", "from": f"{self.today}T00:00:00"}]}}]}
		for e in channex.revision_events(rev):
			out = cm._apply_event(self.conn, e)
			self.assertEqual(out["result"], "modified", out)
		return rev_id

	def in_house(self, nights):
		res = self.book("ota", "bank_transfer", 0, nights=nights, rate=500)
		api.check_in(res.name, room=self.room)
		self.same_day(res.name)
		return frappe.get_doc("Reservation", res.name)

	def all_ota_lines(self, name):
		folios = frappe.get_all("Folio", filters={"reservation": name}, pluck="name")
		return frappe.get_all("Folio Payment", filters={"parent": ("in", folios), "mode": "OTA Prepaid"},
		                      fields=["name", "parent", "amount", "idempotency_key"], order_by="idx asc")

	def settles_even(self, name):
		pos = checkout.settlement_position(name)
		self.assertEqual((pos["owed"], pos["refund_due"]), (0.0, 0.0))

	def test_m1_a_longer_stay_adds_the_platform_difference(self):
		res = self.in_house(2)
		folio = guest_folio(res.name)
		rev = self.modify(res, 3, 500)
		lines = self.all_ota_lines(res.name)
		self.assertEqual([r.amount for r in lines], [1000.0, 500.0])
		self.assertEqual(lines[1].idempotency_key, f"{cp.platform_payment_key(res.name)}:{rev}")
		self.assertEqual(self.guest_net(folio), -1500.0)
		self.assertEqual(float(frappe.db.get_value("Folio", folio, "balance")), -1500.0)
		self.assertNotIn(folio, self.unreconciled())
		self.assertEqual(post_remaining_nights(frappe.get_doc("Reservation", res.name)), 3)
		self.settles_even(res.name)
		# the same revision again adds nothing
		self.modify(frappe.get_doc("Reservation", res.name), 3, 500, rev_id=rev)
		self.assertEqual([r.amount for r in self.all_ota_lines(res.name)], [1000.0, 500.0])

	def test_m1b_the_platform_collects_now_and_the_company_gives_the_nights_back(self):  # HR lote 45, 45h
		res = self.book("property", "credit_card", 0, nights=2, rate=500)
		frappe.db.set_value("Reservation", res.name, "company", _corp("UT Own Credit", 1, rules=("Room", "Laundry")))
		api.check_in(res.name, room=self.room)
		api.post_stay_charge(res.name, "Laundry", "UT shirts", 100)
		self.assertEqual(post_remaining_nights(frappe.get_doc("Reservation", res.name)), 2)
		company = {"reservation": res.name, "folio_type": "Company"}
		laundry = float(frappe.db.get_value("Folio", company, "grand_total")) - 1000
		self.modify(res, 2, 500)
		self.assertEqual(round(float(frappe.db.get_value("Folio", company, "grand_total")), 2), round(laundry, 2))
		self.assertEqual([r.amount for r in self.all_ota_lines(res.name)], [1000.0])
		self.assertEqual(float(frappe.db.get_value("Folio", guest_folio(res.name), "balance")), 0.0)
		self.assertNotIn(guest_folio(res.name), self.unreconciled())

	def test_m2_a_shorter_stay_takes_the_difference_off_without_a_refund(self):
		res = self.in_house(3)
		folio = guest_folio(res.name)
		first = self.all_ota_lines(res.name)
		self.modify(res, 2, 500)
		lines = self.all_ota_lines(res.name)
		self.assertEqual([(r.name, r.amount) for r in lines], [(first[0].name, 1000.0)])
		self.assertFalse(frappe.db.exists("Folio Payment", {"parent": folio, "payment_kind": "Refund"}))
		entries = self.guest_entries(folio, first[0].name)
		self.assertEqual(sorted(((float(e.credit), float(e.debit)) for e in entries), reverse=True),
		                 [(1500.0, 0.0), (0.0, 500.0)])
		credit = next(e for e in entries if float(e.credit))
		debit = next(e for e in entries if float(e.debit))
		self.assertFalse(credit.reversal_of)
		self.assertEqual(debit.reversal_of, credit.name)
		self.assertEqual(float(frappe.db.get_value("Folio", folio, "balance")), self.guest_net(folio))
		self.assertNotIn(folio, self.unreconciled())
		self.assertEqual(post_remaining_nights(frappe.get_doc("Reservation", res.name)), 2)
		self.settles_even(res.name)

	def test_m3_undo_after_a_modification_takes_every_platform_line_off(self):
		res = self.in_house(2)
		folio = guest_folio(res.name)
		self.modify(res, 3, 500)
		self.assertEqual(len(self.all_ota_lines(res.name)), 2)
		api.reverse_check_in(res.name, "Wrong guest")
		self.assertEqual(frappe.db.get_value("Reservation", res.name, "status"), "Confirmed")
		self.assertEqual(self.all_ota_lines(res.name), [])
		self.assertEqual(self.guest_net(folio), 0.0)
		self.assertNotIn(folio, self.unreconciled())

	def test_m4_a_stay_with_no_platform_line_is_not_adjusted(self):
		# in house from before R5: no OTA Prepaid line, the desk took the money by hand
		res = self.book("ota", "bank_transfer", 0, nights=2, rate=500)
		frappe.db.set_value("Reservation", res.name, "ota_collect", cp.HOTEL)
		api.check_in(res.name, room=self.room)
		frappe.db.set_value("Reservation", res.name, "ota_collect", cp.PLATFORM)
		res = frappe.get_doc("Reservation", res.name)
		self.assertEqual(self.all_ota_lines(res.name), [])
		from kamra.folio import open_folio
		folio = open_folio(res)
		api.add_folio_payment(folio, "Cash", 1000, reference="UT HR380 a mano")
		logged = frappe.db.count("Error Log", {"method": "platform payment not adjusted"})
		self.modify(res, 3, 500)
		self.assertEqual(frappe.db.count("Error Log", {"method": "platform payment not adjusted"}), logged + 1)
		self.assertEqual(self.all_ota_lines(res.name), [])
		pays = frappe.get_all("Folio Payment", filters={"parent": folio}, fields=["mode", "amount"])
		self.assertEqual([(p.mode, float(p.amount)) for p in pays], [("Cash", 1000.0)])

	def test_m5_an_advance_that_covered_the_stay_still_gets_the_longer_part(self):
		# the advance paid the whole stay: check-in posts no platform line, and a longer stay posts the difference
		res = self.book("ota", "bank_transfer", 0, nights=2, rate=500)
		self.advance_then_platform(res, float(res.amount_after_tax), "Cash", "UT HR380 anticipo")
		api.check_in(res.name, room=self.room)
		self.assertEqual(self.all_ota_lines(res.name), [])
		rev = self.modify(frappe.get_doc("Reservation", res.name), 3, 500)
		lines = self.all_ota_lines(res.name)
		self.assertEqual([r.amount for r in lines], [500.0])
		self.assertEqual(lines[0].idempotency_key, f"{cp.platform_payment_key(res.name)}:{rev}")
		self.assertNotIn(lines[0].parent, self.unreconciled())
		self.assertEqual(post_remaining_nights(frappe.get_doc("Reservation", res.name)), 3)
		self.settles_even(res.name)

	# --- n. the platform's card comes without its commission (HR-507) -----------

	def net(self, nights=2, arrive_in=0, channel="Despegar", room=None):
		"""A booking of 125 a night and a virtual card, which Despegar sends without its 20%; in house with `room`."""
		res = self.book("ota", "credit_card", arrive_in, nights=nights, rate=100 if channel == "Despegar" else 125,
		                channel=channel)
		if room:
			api.check_in(res.name, room=room)
			self.same_day(res.name)
		return frappe.get_doc("Reservation", res.name)

	def from_before(self):
		"""Payments marked as the card's for more than its part: saved before they were refused (HR-509c)."""
		return patch("kamra.channel_payments.refuse_over_the_card")

	def charge_card(self, res, amount):
		api.add_folio_payment(guest_folio(res.name), "Card", amount, reference="UT HR507",
		                      idempotency_key=f"{cp.VIRTUAL_CARD_KEY}ut:{frappe.generate_hash(length=8)}")

	def fees(self, res):
		return round(sum(float(r.amount) for r in self.all_ota_lines(res.name)), 2)

	def leaves_even(self, res, total):
		"""Nobody is asked for anything more: out, with the bill at `total` and at 0."""
		ctx = checkout.checkout_context(res.name)
		self.assertEqual((ctx["collect"], ctx["refunds"], ctx["virtual_card"]), ([], [], None))
		api.check_out(res.name)
		self.assertEqual(frappe.db.get_value("Reservation", res.name, "status"), "Checked Out")
		folio = guest_folio(res.name)
		row = frappe.db.get_value("Folio", folio, ["grand_total", "balance"], as_dict=True)
		self.assertEqual((round(float(row.grand_total), 2), round(float(row.balance), 2)), (total, 0.0))
		self.assertNotIn(folio, self.unreconciled())

	def test_n1_the_card_is_asked_for_the_price_less_the_commission(self):
		self.tills_on()
		cashier.open_session(PROP, 0)
		frappe.db.set_value("Property", PROP, "deposit_pct", 100)
		frappe.clear_document_cache("Property", PROP)
		res = self.net(arrive_in=1)
		self.assertEqual((api._stay_balance(res.name)["due"], api._deposit_state(res)["due"]), (200.0, 200.0))
		res = self.net(room=self.room)
		(line,) = self.all_ota_lines(res.name)
		self.assertEqual(line.amount, 50.0)
		c, row = self.collection(res.name), self.listed(res.name)
		self.assertEqual((c["state"], c["due"], c["card_fee"], c["card_holds"]), ("to_collect", 200.0, 50.0, 200.0))
		self.assertEqual((row["collector"], row["amount"]), ("Virtual card", 200.0))
		folio = guest_folio(res.name)
		self.assertEqual(api.folio_invoice(folio)["stay"]["virtual_card_due"], 200.0)
		ctx = checkout.checkout_context(res.name)
		self.assertEqual((ctx["virtual_card"]["amount"], [x["amount"] for x in ctx["collect"]]), (200.0, [200.0]))
		self.charge_card(res, 200)
		self.assertEqual(self.collection(res.name)["state"], "collected")
		self.leaves_even(res, 250.0)
		self.assertEqual([r.amount for r in self.all_ota_lines(res.name)], [50.0])
		# only what the card paid came into the till
		self.assertEqual([float(x) for x in frappe.get_all("Cashier Transaction", {"folio": folio}, pluck="amount")],
		                 [200.0])

	def test_n2_a_card_that_brings_a_little_more_or_less_closes_the_bill(self):
		for brings, fee, room in ((199.37, 50.63, self.room), (212.50, 37.50, self.room2)):
			with self.subTest(brings):
				res = self.net(room=room)
				self.charge_card(res, brings)
				self.assertEqual(self.fees(res), fee)
				self.leaves_even(res, 250.0)
		res = self.net(room=make_room(PROP, self.rt, "382"))
		self.charge_card(res, 150)  # too far: it was not charged whole
		self.assertEqual((self.fees(res), cp.card_due(res.name)), (50.0, 50.0))
		self.charge_card(res, 50)
		self.leaves_even(res, 250.0)

	def test_n3_the_stay_gets_shorter(self):
		# the guest leaves after one night of three: the platform sold the three
		res = self.net(nights=3, room=self.room)
		api.early_departure(res.name, "Flight changed")
		self.assertEqual(cp.card_due(res.name), 300.0)
		self.charge_card(res, 300)
		self.leaves_even(res, 375.0)
		# the channel takes a night off a stay whose card was charged
		res = self.net(nights=5, room=self.room2)
		self.charge_card(res, 500)
		self.modify(res, 4, 100, ptype="credit_card", channel="Despegar")
		self.assertEqual(self.fees(res), 100.0)
		(refund,) = checkout.checkout_context(res.name)["refunds"]
		self.assertEqual((refund["kind"], refund["amount"]), ("virtual_card", 100.0))
		api.refund_folio_payment(refund["folio"], amount=100, payment_row=refund["payment_row"], reason="UT shorter")
		self.assertEqual(self.fees(res), 100.0)
		self.assertEqual(self.collection(res.name)["state"], "collected")

	def test_n4_one_that_does_not_come_pays_the_fee_with_the_card(self):
		from kamra.night_audit import eod_mark_no_show
		frappe.db.set_value("Property", PROP, "no_show_charge", "Full Stay")
		frappe.clear_document_cache("Property", PROP)

		def balance(res):
			return round(float(frappe.db.get_value("Folio", guest_folio(res.name), "balance")), 2)
		res = self.net()
		eod_mark_no_show(res.name)
		self.assertEqual((balance(res), self.fees(res)), (250.0, 0))
		self.assertEqual((self.collection(res.name)["due"], self.listed(res.name)["amount"]), (200.0, 200.0))
		self.charge_card(res, 200)
		self.assertEqual((balance(res), self.fees(res)), (0.0, 50.0))
		self.assertIsNone(self.listed(res.name))
		# the platform does not pay it after all: the fee comes off, and the card gets back what it paid
		folio = guest_folio(res.name)
		api.void_folio_charge(folio, frappe.db.get_value("Folio Charge", {"parent": folio}, "name"), reason="UT not paid")
		self.assertEqual((balance(res), self.fees(res)), (-200.0, 0))
		self.assertNotIn(folio, self.unreconciled())
		# the card charged before the guest did not come
		res = self.net()
		api.record_advance(res.name, 200, "Card", reference="UT HR507",
		                   idempotency_key=f"{cp.VIRTUAL_CARD_KEY}ut:{res.name}")
		eod_mark_no_show(res.name)
		self.assertEqual((balance(res), self.fees(res)), (0.0, 50.0))
		self.assertIsNone(self.listed(res.name))

	def test_n5_the_platform_says_now_that_it_pays_another_way(self):
		res = self.net(room=self.room)
		self.modify(res, 2, 100, channel="Despegar")  # by transfer: all of it
		self.assertEqual(self.fees(res), 250.0)
		self.modify(res, 2, 105, collect="property", ptype=None, channel="Despegar")  # the guest pays the rest here
		self.assertEqual((self.fees(res), api._stay_balance(res.name)["due"]), (40.0, 210.0))
		# the card was charged already: it is not paid twice
		res = self.net(room=self.room2)
		self.charge_card(res, 200)
		self.modify(res, 2, 100, channel="Despegar")
		self.assertEqual(self.fees(res), 50.0)
		self.leaves_even(res, 250.0)

	def test_n6_undoing_the_check_in_takes_the_commission_off(self):
		res = self.net(room=self.room)
		self.assertEqual(self.fees(res), 50.0)
		api.reverse_check_in(res.name, "Wrong guest")
		self.assertEqual((self.all_ota_lines(res.name), api._stay_balance(res.name)["due"]), ([], 200.0))

	def test_n7_the_card_of_another_platform_brings_the_whole_price(self):
		res = self.net(channel="Booking.com", room=self.room)
		self.assertEqual((self.fees(res), cp.card_due(res.name), self.collection(res.name)["card_fee"]), (0, 250.0, 0.0))
		self.charge_card(res, 200)
		self.assertEqual((self.fees(res), cp.card_due(res.name)), (0, 50.0))

	def test_n8_no_whatsapp_asks_the_guest_for_what_the_card_pays(self):
		from unittest.mock import patch

		from kamra import whatsapp
		res = self.net(arrive_in=1)
		frappe.db.set_value("Guest", res.guest, "phone", "+91 90000 50700")
		api.add_folio_charge(open_folio(res), "Misc", "Airport transfer", 30)
		extra = round(api.stay_due(res.name) - 200, 2)
		with patch.object(whatsapp, "_conn", return_value=frappe._dict(tpl_payment_request="pay")), \
				patch("kamra.payments.create_payment_link", return_value={"url": "https://pay.example/ut"}), \
				patch.object(whatsapp, "send_template", return_value={"ok": True}) as sent:
			self.assertRaisesRegex(frappe.ValidationError, "to the virtual card",
			                       whatsapp.send_payment_request, res.name, 250)
			sent.assert_not_called()
			self.assertEqual(whatsapp.send_payment_request(res.name, extra)["payment_link"], "https://pay.example/ut")

	def test_n9_what_the_hotel_gives_back_never_moves_the_commission(self):
		from kamra.folio import post_allowance

		def gives_back(res, amount):
			post_allowance(guest_folio(res.name), amount, "UT noise")
			if cp.card_due(res.name):
				self.charge_card(res, cp.card_due(res.name))
			(refund,) = checkout.checkout_context(res.name)["refunds"]
			self.assertEqual(refund["amount"], amount)
			api.refund_folio_payment(refund["folio"], amount, refund["mode"], "UT noise")
			self.assertEqual((self.collection(res.name)["state"], cp.card_due(res.name)), ("collected", 0.0))
		# what the card brings, its commission and the allowances; 0: it is charged after the allowance
		for i, (brings, fee, allowances) in enumerate((
				(200, 50.0, (10,)), (0, 50.0, (10,)), (203.5, 46.5, (5, 5)), (200, 50.0, (30,)))):
			with self.subTest(brings=brings, allowances=allowances):
				res = self.net(room=make_room(PROP, self.rt, f"39{i}"))
				if brings:
					self.charge_card(res, brings)
				for amount in allowances:
					gives_back(res, amount)
				self.assertEqual(self.fees(res), fee)
				self.leaves_even(res, 250.0 - sum(allowances))
		# an extra paid with the card once it was charged whole is not less commission either
		res = self.net(room=self.room)
		self.charge_card(res, 200)
		api.add_folio_charge(guest_folio(res.name), "Misc", "Dinner", 10)
		self.assertRaisesRegex(frappe.ValidationError, "nothing left", self.charge_card, res, api.stay_due(res.name))
		with self.from_before():
			self.charge_card(res, api.stay_due(res.name))
		self.assertEqual(self.fees(res), 50.0)
		# given back whole before the arrival and charged again: what it brings now
		res = self.net(arrive_in=1)
		self.charge_advance(res, 200)
		api.refund_folio_payment(guest_folio(res.name), 200, "Card", "UT wrong card")
		self.assertEqual(cp.card_due(res.name), 200.0)
		self.charge_advance(res, 203.5)
		self.assertEqual((self.collection(res.name)["card_fee"], cp.card_due(res.name)), (46.5, 0.0))

	def charge_advance(self, res, amount):
		api.record_advance(res.name, amount, "Card", reference="UT HR507",
		                   idempotency_key=f"{cp.VIRTUAL_CARD_KEY}ut:{frappe.generate_hash(length=8)}")

	def test_n10_a_fee_below_what_was_sold_is_paid_by_its_own_part_of_the_card(self):
		from kamra.night_audit import eod_mark_no_show  # it charges the first night only
		res = self.net(nights=10)
		eod_mark_no_show(res.name)
		folio = guest_folio(res.name)
		self.assertEqual((float(frappe.db.get_value("Folio", folio, "balance")), cp.card_due(res.name)), (125.0, 100.0))
		self.charge_card(res, 10)
		self.assertEqual((self.fees(res), float(frappe.db.get_value("Folio", folio, "balance"))), (25.0, 90.0))
		self.assertEqual((self.collection(res.name)["due"], self.listed(res.name)["amount"]), (90.0, 90.0))
		self.charge_card(res, 90)
		self.assertEqual((self.fees(res), float(frappe.db.get_value("Folio", folio, "balance"))), (25.0, 0.0))
		self.assertIsNone(self.listed(res.name))

	def test_n11_the_card_is_never_charged_more_than_what_is_left_of_the_fee(self):  # HR-513
		from kamra.night_audit import eod_mark_no_show  # it charges the first night only
		for channel, left in (("Booking.com", 125.0), ("Despegar", 100.0)):
			with self.subTest(channel):
				res = self.net(channel=channel)
				eod_mark_no_show(res.name)
				folio = guest_folio(res.name)
				self.assertEqual(api.folio_invoice(folio)["stay"]["virtual_card_due"], left)
				self.assertRaisesRegex(frappe.ValidationError, "to the virtual card", self.charge_card, res, 250)
				self.charge_card(res, left)
				self.assertEqual(float(frappe.db.get_value("Folio", folio, "balance")), 0.0)
				self.assertRaisesRegex(frappe.ValidationError, "nothing left", self.charge_card, res, 10)

	def taxed(self, res, nights):
		"""The guest's document puts 10% on its nights of 125."""
		for row in res.night_rates:
			frappe.db.set_value("Reservation Night Rate", row.name, "gst_rate", 10)
		frappe.db.set_value("Reservation", res.name, {
			"amount_before_tax": 125 * nights, "tax_amount": 12.5 * nights, "amount_after_tax": 137.5 * nights})

	def test_n16_of_a_fee_the_card_is_asked_for_its_part_and_the_guest_for_their_tax(self):  # HR-513b
		from kamra.night_audit import eod_mark_no_show
		# the card without Despegar's 20%; the fee the platform says is the platform's, all of it
		for channel, nights, said, card, guest in (
				("Despegar", 1, None, 100.0, 12.5), ("Despegar", 2, None, 100.0, 12.5), ("Despegar", 2, 100, 100.0, 0.0),
				("Booking.com", 1, None, 125.0, 12.5), ("Booking.com", 2, None, 125.0, 12.5), ("Booking.com", 2, 125, 125.0, 0.0)):
			for ends in ("cancelled",) if said else ("cancelled", "no show"):
				with self.subTest(channel=channel, nights=nights, said=said, ends=ends):
					res = self.net(nights=nights, channel=channel)
					self.taxed(res, nights)
					if ends == "no show":
						eod_mark_no_show(res.name)
					else:
						frappe.db.set_value("Reservation", res.name, "ota_free_cancel_until", add_days(self.today, -1))
						self.cancel(res, fee=said, ota_name=channel)
					folio = guest_folio(res.name)
					stay = api.folio_invoice(folio)["stay"]
					self.assertEqual((cp.card_due(res.name), stay["virtual_card_due"], stay["guest_due"]), (card, card, guest))
					self.assertEqual((self.collection(res.name)["due"], self.listed(res.name)["amount"]), (card, card))
					self.assertRaisesRegex(frappe.ValidationError, "to the virtual card", self.charge_card, res, card * 1.1)
					self.charge_card(res, card)
					self.assertAlmostEqual(float(frappe.db.get_value("Folio", folio, "balance")), guest, 2)
					self.assertEqual((self.collection(res.name)["collector"], self.collection(res.name)["due"]),
					                 ("Hotel" if guest else "Virtual card", guest))

	def ends(self, res, said=None, no_show=False):
		"""It is cancelled late, with the fee the platform says if it does, or it does not come."""
		from kamra.night_audit import eod_mark_no_show
		if no_show:
			eod_mark_no_show(res.name)
		else:
			frappe.db.set_value("Reservation", res.name, "ota_free_cancel_until", add_days(self.today, -1))
			self.cancel(res, fee=said, ota_name=res.channel)
		return frappe.get_doc("Reservation", res.name)

	def test_n17_a_card_charged_before_it_was_cancelled_gets_back_all_but_its_part_of_the_fee(self):  # HR-513c
		# 2 nights of 125, 100 without Despegar's 20%, and a fee of 1
		for charged, said, no_show in ((200, None, False), (200, None, True), (200, 100, False), (150, None, False)):
			with self.subTest(charged=charged, said=said, no_show=no_show):
				res = self.net()
				self.charge_advance(res, charged)
				res, over = self.ends(res, said, no_show), charged - 100.0
				self.assertEqual((self.collection(res.name)["refund"], self.listed(res.name)["amount"], self.fees(res),
				                  -float(frappe.db.get_value("Folio", guest_folio(res.name), "balance"))), (over, over, 25.0, over))
				if not no_show:
					self.assertEqual(api.cancellation_letter(res.name)["reservation"]["refund_due"], 0.0)  # the card's, not the guest's
				self.assertRaisesRegex(frappe.ValidationError, "is due back", self.give_back, res, over + 1)
				self.give_back(res, over)
				self.assertEqual((self.collection(res.name)["state"], self.fees(res), cp.card_due(res.name),
				                  float(frappe.db.get_value("Folio", guest_folio(res.name), "balance"))), ("settled", 25.0, 0.0, 0.0))

	def test_n18_what_is_over_on_the_card_goes_back_whole_and_the_guest_is_asked_for_theirs(self):  # HR-513c
		for channel, no_show, part in (
				("Booking.com", False, 125.0), ("Booking.com", True, 125.0), ("Expedia", False, 125.0), ("Despegar", False, 100.0)):
			with self.subTest(channel=channel, no_show=no_show):
				res = self.net(channel=channel)
				self.taxed(res, 2)
				self.charge_advance(res, part * 2)
				res = self.ends(res, no_show=no_show)
				folio = guest_folio(res.name)
				c, inv = self.collection(res.name), api.folio_invoice(folio)
				self.assertEqual((c["state"], c["refund"], c["due"]), ("refund_due", part, 12.5))
				self.assertEqual([(r["collector"], r["state"], r["amount"]) for r in cp.to_collect(PROP)["rows"]
				                  if r["name"] == res.name], [("Virtual card", "refund", part),
				                                              ("Hotel", "no_show" if no_show else "cancelled", 12.5)])
				self.assertEqual((inv["refundable"][0]["over"], inv["stay"]["guest_due"]), (part, 12.5))
				if not no_show:
					self.assertEqual(api.cancellation_letter(res.name)["reservation"]["refund_due"], 0.0)  # the card's, not the guest's
				self.assertRaisesRegex(frappe.ValidationError, "is due back", self.give_back, res, part + 1)
				self.give_back(res, part)
				c = self.collection(res.name)
				self.assertEqual((c["state"], c["collector"], c["due"], float(frappe.db.get_value("Folio", folio, "balance"))),
				                 ("to_collect", "Hotel", 12.5, 12.5))
		# in house, a night less and an extra of 90: the same as check-out says
		res = self.net(channel="Booking.com", room=self.room)
		self.charge_card(res, 250)
		api.add_folio_charge(guest_folio(res.name), "Misc", "UT extra", 90)
		self.modify(res, 1, 125, ptype="credit_card")
		ctx = checkout.checkout_context(res.name)
		self.assertEqual(([x["amount"] for x in ctx["collect"]], [(x["kind"], x["amount"]) for x in ctx["refunds"]]),
		                 ([90.0], [("virtual_card", 125.0)]))
		self.assertEqual([(r["state"], r["amount"]) for r in cp.to_collect(PROP)["rows"] if r["name"] == res.name],
		                 [("refund", 125.0), ("in_house", 90.0)])
		self.assertEqual(api.stay_due(res.name), 90.0)
		self.assertEqual([r["balance_due"] for r in api.front_desk_snapshot(PROP)["in_house"] if r["name"] == res.name], [90.0])
		api.add_folio_payment(guest_folio(res.name), "Cash", 90)
		self.give_back(res, 125)
		self.leaves_even(res, 215.0)

	def test_n21_what_is_over_on_the_card_is_listed_when_the_guest_owes_just_that(self):  # HR-517
		# a fee of 125 and 12.5 of tax, all 137.5 charged to the card: the bill is at zero, and both are still pending
		for no_show in (False, True):
			with self.subTest(no_show=no_show):
				res = self.net(channel="Booking.com")
				self.taxed(res, 2)
				self.charge_advance(res, 137.5)
				res = self.ends(res, no_show=no_show)
				c = self.collection(res.name)
				self.assertEqual((c["state"], c["refund"], c["due"]), ("refund_due", 12.5, 12.5))
				listed = lambda: [(r["collector"], r["state"], r["amount"]) for r in cp.to_collect(PROP)["rows"] if r["name"] == res.name]
				owes = ("Hotel", "no_show" if no_show else "cancelled", 12.5)
				self.assertEqual(listed(), [("Virtual card", "refund", 12.5), owes])
				self.give_back(res, 12.5)
				self.assertEqual(listed(), [owes])
				api.add_folio_payment(guest_folio(res.name), "Cash", 12.5)
				self.assertEqual(listed(), [])

	def test_n22_the_no_show_window_gives_the_card_its_own_and_the_guest_theirs(self):  # HR-519
		# 2 nights of 125 and 12.5 of tax a night; the fee is one. (channel, on the card, in cash, the card's, the guest's, owed)
		from kamra import night_audit
		for channel, charged, cash, card, credit, owes in (
				("Booking.com", 250, 0, 125.0, 0.0, 12.5), ("Despegar", 200, 0, 100.0, 0.0, 12.5),
				("Booking.com", 137.5, 0, 12.5, 0.0, 12.5), ("Booking.com", 250, 40, 125.0, 27.5, 0.0),
				("Booking.com", 125, 40, 0.0, 27.5, 0.0)):
			with self.subTest(channel=channel, charged=charged, cash=cash):
				res = self.net(channel=channel)
				self.taxed(res, 2)
				self.charge_advance(res, charged)
				if cash:
					api.add_folio_payment(guest_folio(res.name), "Cash", cash)
				pre = night_audit.no_show_preview(res.name)
				out = night_audit.eod_mark_no_show(res.name)
				self.assertEqual((pre["card_after"], pre["credit_after"], pre["owes_after"]), (card, credit, owes))
				self.assertEqual((out["card"], out["credit"], out["owes"]), (card, credit, owes))
				listed = [r["credit"] for r in night_audit.no_show_credits(PROP) if r["reservation"] == res.name]
				self.assertEqual(listed, [card + credit])
				if not credit:
					self.assertRaisesRegex(frappe.ValidationError, "back to that card", night_audit.settle_no_show_credit,
					                       res.name, "Keep as forfeited deposit", "UT")
				night_audit.settle_no_show_credit(res.name, "Refund", "UT", mode="Cash")
				folio = frappe.get_doc("Folio", guest_folio(res.name))
				marked = {p.name for p in folio.payments if cp.is_virtual_card_payment(p)}
				back = [(p.mode == "Cash", p.refund_of in marked, -p.amount) for p in folio.payments if p.amount < 0]
				self.assertEqual(back, [(False, True, card)] * bool(card) + [(True, False, credit)] * bool(credit))
				self.assertAlmostEqual(folio.balance, owes, 2)
				self.assertEqual([(r["collector"], r["state"], r["amount"]) for r in cp.to_collect(PROP)["rows"]
				                  if r["name"] == res.name], [("Hotel", "no_show", owes)] * bool(owes))

	def test_n24_the_commission_takes_nothing_of_what_the_guest_paid_here(self):  # HR-520
		# Despegar, 2 nights of 125 and the fee of one, or of both: (tax, on the card, in cash, the fee, the card's, the guest's)
		from kamra import night_audit
		for tax, charged, cash, basis, card, credit in (
				(False, 200, 40, "First Night", 100.0, 40.0), (True, 200, 40, "First Night", 100.0, 27.5),
				(True, 200, 25, "First Night", 100.0, 12.5), (False, 200, 60, "Full Stay", 0.0, 60.0)):
			with self.subTest(tax=tax, charged=charged, cash=cash, basis=basis):
				frappe.db.set_value("Property", PROP, "no_show_charge", basis)
				frappe.clear_document_cache("Property", PROP)
				res = self.net()
				if tax:
					self.taxed(res, 2)
				if charged:
					self.charge_advance(res, charged)
				api.record_advance(res.name, cash, "Cash", reference="UT HR520")
				pre = night_audit.no_show_preview(res.name)
				out = night_audit.eod_mark_no_show(res.name)
				self.assertEqual((pre["card_after"], pre["credit_after"], pre["owes_after"]), (card, credit, 0.0))
				self.assertEqual((out["card"], out["credit"], out["owes"]), (card, credit, 0.0))
				self.assertEqual((self.collection(res.name)["refund"], self.listed(res.name)["amount"],
				                  [r["credit"] for r in night_audit.no_show_credits(PROP) if r["reservation"] == res.name]),
				                 (card + credit, card + credit, [card + credit]))
				fee = self.fees(res)
				for action in ("Keep as forfeited deposit", "Refund"):
					frappe.db.savepoint("ut_n24")
					night_audit.settle_no_show_credit(res.name, action, "UT", mode="Cash")
					self.assertEqual((float(frappe.db.get_value("Folio", guest_folio(res.name), "balance")), self.fees(res)), (0.0, fee))
					self.assertIsNone(self.listed(res.name))
					frappe.db.rollback(save_point="ut_n24")
		# the card not charged its part (L60, D-HR-170): it is asked the rest of it first, and the guest's cash
		# goes back whole after it; before, the bill gives back only what is over the fee: (on the card, in cash,
		# the card's rest, what is over the fee now)
		for charged, cash, rest, over in ((48, 60, 52.0, 8.0), (0, 130, 100.0, 5.0)):
			with self.subTest(charged=charged, cash=cash):
				frappe.db.set_value("Property", PROP, "no_show_charge", "First Night")
				res = self.net()
				if charged:
					self.charge_advance(res, charged)
				api.record_advance(res.name, cash, "Cash", reference="UT HR520")
				pre = night_audit.no_show_preview(res.name)
				out = night_audit.eod_mark_no_show(res.name)
				res = frappe.get_doc("Reservation", res.name)
				self.assertEqual((pre["card_due_after"], pre["card_after"], pre["credit_after"], pre["owes_after"]), (rest, 0.0, cash, 0.0))
				self.assertEqual((out["card"], out["credit"], out["owes"]), (0.0, over, 0.0))
				self.assertEqual(self.screens(res), (("to_collect", "Virtual card", rest, cash), ("Virtual card", rest), rest))
				self.then_the_card(res, rest, cash)
				self.assertEqual(self.fees(res), 25.0)  # the commission takes nothing of the guest's
				res.db_set("status", "Cancelled", update_modified=False)

	def test_n25_an_advance_in_cash_before_it_was_cancelled_goes_back_whole(self):  # HR-520
		# Despegar, 2 nights of 125; the fee it says, without its 20%: (on the card, in cash, the fee, the card's, the guest's)
		for charged, cash, said, card, credit in ((200, 60, 200, 0.0, 60.0), (200, 60, 100, 100.0, 60.0)):
			with self.subTest(charged=charged, cash=cash, said=said):
				res = self.net()
				api.record_advance(res.name, cash, "Cash", reference="UT HR520")
				self.charge_advance(res, charged)
				res, back = self.ends(res, said), card + credit
				letter = lambda: api.cancellation_letter(res.name)["reservation"]["refund_due"]
				self.assertEqual((self.collection(res.name)["refund"], self.listed(res.name)["amount"], letter(),
				                  -float(frappe.db.get_value("Folio", guest_folio(res.name), "balance"))), (back, back, credit, back))
				if card:
					self.give_back(res, card)
					self.assertEqual((self.collection(res.name)["refund"], self.listed(res.name)["amount"]), (credit, credit))
		# the card charged a part of its own (L60, D-HR-170): it is asked the rest first, and the guest's cash goes
		# back whole after it; the letter says so from the start
		res = self.net()
		api.record_advance(res.name, 60, "Cash", reference="UT HR520")
		self.charge_advance(res, 48)
		res = self.ends(res, 100)
		letter = lambda: api.cancellation_letter(res.name)["reservation"]["refund_due"]
		self.assertEqual((self.collection(res.name)["refund"], self.listed(res.name)["amount"], letter(),
		                  -float(frappe.db.get_value("Folio", guest_folio(res.name), "balance"))), (0.0, 52.0, 60.0, 8.0))
		self.charge_card(res, 52)
		self.assertEqual((self.collection(res.name)["refund"], self.listed(res.name)["amount"], letter()), (60.0, 60.0, 60.0))
		# cancelled with nothing on the card: it is asked for all of its part, and then the guest gets theirs back
		res = self.net()
		api.record_advance(res.name, 10, "Cash", reference="UT HR520")
		res = self.ends(res, 100)
		self.assertEqual((self.listed(res.name)["amount"], letter()), (100.0, 10.0))
		self.charge_card(res, 100)
		self.assertEqual((self.collection(res.name)["refund"], self.listed(res.name)["amount"], letter()), (10.0, 10.0, 10.0))

	def test_n23_a_booking_that_ended_is_not_asked_for_the_advance_it_had_to_pay(self):  # HR-519
		# 250 asked for in advance, the fee is 125: what is pending is the fee not paid, as the page says above
		frappe.db.set_value("Property", PROP, "deposit_pct", 100)
		for paid, no_show, due in ((125, False, 0.0), (125, True, 0.0), (100, False, 25.0), (200, False, 0.0)):
			with self.subTest(paid=paid, no_show=no_show):
				res = self.net(channel="Booking.com")
				self.charge_advance(res, paid)
				self.assertEqual(deposit_state(res)["due"], 250.0 - paid)
				res = self.ends(res, no_show=no_show)
				state = deposit_state(res)
				self.assertEqual((state["due"], state["expected"], api.stay_due(res.name)), (due, 0.0, due))

	def test_n26_a_refund_says_what_is_the_cards_and_what_is_the_guests(self):  # HR-530
		# 2 nights of 125, all on the card, and the fee of one: half of it goes back to the card, and what the guest paid here to them
		for channel, charged in (("Booking.com", 250), ("Expedia", 250), ("Despegar", 200)):
			for no_show in (False, True):
				for cash in (0, 31.25):
					with self.subTest(channel=channel, no_show=no_show, cash=cash):
						res, card = self.net(channel=channel), charged / 2
						if cash:
							api.record_advance(res.name, cash, "Cash", reference="UT HR530")
						self.charge_advance(res, charged)
						res = self.ends(res, no_show=no_show)
						c, row, bill = self.collection(res.name), self.listed(res.name), api.folio_invoice(guest_folio(res.name))
						self.assertEqual((c["state"], c["refund"], row["amount"]), ("refund_due", card + cash, card + cash))
						self.assertEqual((c["refund_parts"], row["parts"]), ({"card": card, "guest": cash},) * 2 if cash else (None, None))
						# what the guest is told is theirs, by mail and in the letter, never has the card's
						mail = lambda c: dict(api._booking_summary_amounts(res, api._stay_balance(res.name), c)).get("In your favour", 0.0)
						self.assertEqual((c["guest_refund"], mail(c)), (cash, cash))
						if not no_show:
							self.assertEqual(self.letter(res), (cash, cash))
						self.assertEqual([x["over"] for x in bill["refundable"] if x.get("over")], [card])
						self.give_back(res, card)
						c, row = self.collection(res.name), self.listed(res.name) or {}
						left = {"card": 0.0, "guest": cash} if cash else None
						self.assertEqual((c["refund"], c["refund_parts"], row.get("amount", 0), row.get("parts")), (cash, left, cash, left))
						self.assertEqual((c["guest_refund"], mail(c)), (cash, cash))
						if not no_show:  # the same once the card has its own
							self.assertEqual(self.letter(res), (cash, cash))

	def letter(self, res):
		out = api.cancellation_letter(res.name)["reservation"]
		return out["advance_paid"], out["refund_due"]

	def says(self, res, refund, parts, guest, letter=None):
		"""What the page, Today and, with `letter`, the cancellation letter say there is to give back. A card
		payment without the card's mark is asked first (D-HR-169): Today, as the page, asks whose it was and the
		letter gives no figure; the desk answers what the one rule of whose each payment is says
		(answer_as_the_rule), and then each says the same figures."""
		c = self.collection(res.name)
		self.assertEqual((c["refund"], c["refund_parts"], c["guest_refund"]), (refund, parts, guest))
		if c["ask"]:
			rows = [r for r in cp.to_collect(PROP)["rows"] if r["name"] == res.name]
			self.assertEqual([(r["state"], r["amount"]) for r in rows], [("ask", None)])
			if letter:
				self.assertEqual(self.letter(res), (None, None))
			self.answer_as_the_rule(res.name)
			c = self.collection(res.name)
			self.assertEqual((c["ask"], c["refund"], c["refund_parts"], c["guest_refund"]), ([], refund, parts, guest))
		rows = [r for r in cp.to_collect(PROP)["rows"] if r["name"] == res.name]
		if letter:
			self.assertEqual(self.letter(res), letter)
		self.assertEqual(sum(r["amount"] for r in rows if r["state"] == "refund"), refund)
		self.assertEqual([r["parts"] for r in rows], [parts] * bool(refund))

	def test_n27_whose_each_payment_is_is_one_rule_for_the_desk_and_the_guest(self):  # HR-530
		says = self.says
		for channel, card in (("Booking.com", 250.0), ("Despegar", 200.0)):
			with self.subTest(channel=channel):
				frappe.db.savepoint("ut_n27")

				def booked(*pays):
					res = self.net(channel=channel, arrive_in=30)
					for mode, amount in pays:
						api.record_advance(res.name, amount, mode, reference="UT HR530")
					return res

				def mine(x):
					return {"card": 0.0, "guest": x}

				# given back to the card in two goes, one before it was cancelled
				res = booked(("Cash", 40))
				self.charge_advance(res, card)
				self.give_back(res, card / 2)
				res = self.cancel(res, ota_name=channel)
				says(res, card / 2 + 40, {"card": card / 2, "guest": 40.0}, 40.0, (40.0, 40.0))
				self.give_back(res, card / 2)
				says(res, 40.0, mine(40.0), 40.0, (40.0, 40.0))
				# nothing on the card: cash, or cash and the guest's own card
				says(self.cancel(booked(("Cash", 40)), ota_name=channel), 40.0, mine(40.0), 40.0, (40.0, 40.0))
				says(self.cancel(booked(("Cash", 40), ("Card", 60)), ota_name=channel), 100.0, mine(100.0), 100.0, (100.0, 100.0))
				# one by card at the desk, not marked, of just what the card brings: it is the platform's
				says(self.cancel(booked(("Card", card)), ota_name=channel), card, None, 0.0, (0.0, 0.0))
				says(self.cancel(booked(("Cash", 40), ("Card", card)), ota_name=channel), card + 40,
				     {"card": card, "guest": 40.0}, 40.0, (40.0, 40.0))
				# cancelled late, and the card charged a part since: it is asked the rest, and the guest's goes back
				# whole after it (L60, D-HR-170), not on the fee
				res = self.net(channel="Booking.com")
				api.record_advance(res.name, 40, "Cash", reference="UT HR530")
				res = self.ends(res)
				self.charge_card(res, 85)
				self.assertEqual((self.letter(res), cp.card_due(res.name)), ((40.0, 40.0), 40.0))
				self.charge_card(res, 40)
				self.assertEqual((self.letter(res), cp.card_due(res.name)), ((40.0, 40.0), 0.0))
				# paid on the group's bill, and one of its rooms cancelled
				res, other = booked(), booked()
				group = frappe.get_doc({"doctype": "Group Booking", "property": PROP, "group_name": "UT HR530",
					"status": "Confirmed"}).insert(ignore_permissions=True, ignore_mandatory=True).name
				for r in (res, other):
					frappe.db.set_value("Reservation", r.name, "group_booking", group)
				bill = open_group_folio(group)
				api.add_folio_payment(bill, "Cash", 60, reference="UT HR530", kind="Advance")
				# told on the one that stays, whose check-out gives it back, not on the cancelled one (told_on, 68N-9)
				says(self.cancel(frappe.get_doc("Reservation", res.name), ota_name=channel), 0.0, None, 0.0, (0.0, 0.0))
				self.assertEqual([(r["name"], r["amount"], r["parts"]) for r in cp.to_collect(PROP)["rows"]
				                  if r["state"] == "refund" and r["name"] in (res.name, other.name)], [(other.name, 60.0, mine(60.0))])
				frappe.db.rollback(save_point="ut_n27")  # its two rooms are for sale again

	def test_n28_one_not_marked_is_the_cards_after_the_platform_sold_other_nights(self):  # HR-531
		for channel, rate in (("Booking.com", 125), ("Despegar", 100)):
			for nights, late in ((1, False), (3, False), (1, True), (3, True)):
				with self.subTest(channel=channel, nights=nights, late=late):
					res = self.net(channel=channel, arrive_in=0 if late else 30)
					api.record_advance(res.name, 40, "Cash", reference="UT HR531")
					api.record_advance(res.name, 2 * rate, "Card", reference="UT HR531")
					with patch.object(frappe, "in_test", False):  # with its history, as outside the tests
						self.modify(res, nights, rate, ptype="credit_card", channel=channel)
					self.assertTrue(frappe.db.exists("Version", {"ref_doctype": "Reservation", "docname": res.name}))
					# the guest pays another night with their own card: it is not what the card brought
					api.record_advance(res.name, 125, "Card", reference="UT HR531")
					res = self.ends(res) if late else self.cancel(res, ota_name=channel)
					card = float(rate if late else 2 * rate)
					self.says(res, card + 165, {"card": card, "guest": 165.0}, 165.0, (165.0, 165.0))

	def test_n29_of_two_not_marked_the_whole_one_is_the_cards(self):  # HR-531
		# the guest's own card pays just what the platform's pays of the fee, and the platform's is charged whole after
		for channel, rate in (("Booking.com", 125.0), ("Despegar", 100.0)):
			for pays in ((rate, 2 * rate), (2 * rate, rate)):
				for no_show in (False, True):
					with self.subTest(channel=channel, pays=pays, no_show=no_show):
						res = self.net(channel=channel)
						for amount in pays:
							api.record_advance(res.name, amount, "Card", reference="UT HR531")
						res = self.ends(res, no_show=no_show)
						self.says(res, 2 * rate, {"card": rate, "guest": rate}, rate, None if no_show else (rate, rate))

	def test_n30_the_commission_is_on_the_bill_of_one_that_ended_also_when_it_is_not_marked(self):  # HR-531
		from kamra import night_audit
		for cash in (0.0, 40.0):
			for no_show in (False, True):
				with self.subTest(cash=cash, no_show=no_show):
					res = self.net()
					if cash:
						api.record_advance(res.name, cash, "Cash", reference="UT HR531")
					api.record_advance(res.name, 200, "Card", reference="UT HR531")
					pre = night_audit.no_show_preview(res.name) if no_show else None
					res = self.ends(res, no_show=no_show)
					if pre:
						self.assertEqual(pre["card_after"] + pre["credit_after"], 100.0 + cash)
					letter = None if no_show else (cash, cash)
					self.assertEqual(self.fees(res), 25.0)
					self.says(res, 100.0 + cash, {"card": 100.0, "guest": cash} if cash else None, cash, letter)
					folio = frappe.get_doc("Folio", guest_folio(res.name))
					api.refund_folio_payment(folio.name, amount=100, reason="UT",
					                         payment_row=next(p.name for p in folio.payments if p.mode == "Card"))
					self.assertEqual((self.fees(res), float(frappe.db.get_value("Folio", folio.name, "balance"))), (25.0, -cash))
					self.says(res, cash, {"card": 0.0, "guest": cash} if cash else None, cash, letter)
		# charged once it was cancelled: nothing is left to ask for
		res = self.ends(self.net())
		api.add_folio_payment(guest_folio(res.name), "Card", 100, reference="UT HR531")
		self.assertEqual((self.fees(res), self.collection(res.name)["state"], self.listed(res.name)["state"]), (25.0, "settled", "ask"))
		self.answer(res.name, True)  # D-HR-169: the card's, once the desk says so
		self.assertEqual((self.fees(res), self.collection(res.name)["state"], self.listed(res.name)), (25.0, "settled", None))

	def test_n31_the_letter_gives_back_what_the_page_says_is_the_guests(self):  # HR-531
		# what their group still owes is kept for it
		res, other = self.net(channel="Booking.com", arrive_in=30), self.net(channel="Booking.com", arrive_in=30)
		api.record_advance(res.name, 40, "Cash", reference="UT HR531")
		self.charge_advance(res, 250)
		group = frappe.get_doc({"doctype": "Group Booking", "property": PROP, "group_name": "UT HR531",
			"status": "Confirmed"}).insert(ignore_permissions=True, ignore_mandatory=True).name
		for r in (res, other):
			frappe.db.set_value("Reservation", r.name, "group_booking", group)
		res = self.cancel(frappe.get_doc("Reservation", res.name))
		self.says(res, 250.0, None, 0.0, (40.0, 0.0))
		self.charge_advance(other, 250)  # and theirs again once it owes nothing
		self.says(res, 290.0, {"card": 250.0, "guest": 40.0}, 40.0, (40.0, 40.0))

	def test_n32_the_letter_counts_what_was_charged_to_the_bill_since(self):  # HR-531
		res = self.net()
		api.record_advance(res.name, 40, "Cash", reference="UT HR531")
		self.charge_advance(res, 100)
		res = self.ends(res)
		self.says(res, 40.0, {"card": 0.0, "guest": 40.0}, 40.0, (40.0, 40.0))
		api.add_folio_charge(guest_folio(res.name), "Laundry", "UT HR531", 22.4)
		left = -float(frappe.db.get_value("Folio", guest_folio(res.name), "balance"))
		self.assertTrue(0 < left < 40)
		self.says(res, left, {"card": 0.0, "guest": left}, left, (40.0, left))
		api.add_folio_charge(guest_folio(res.name), "Laundry", "UT HR531", 40)
		self.assertEqual(self.letter(res), (40.0, 0.0))

	def test_n33_today_asks_the_card_only_what_it_was_not_charged_without_its_mark(self):  # HR-531b
		# in house, the card charged at the desk without its mark for 2 nights, and the platform sells 3
		for channel, rate, room in (("Booking.com", 125.0, self.room), ("Despegar", 100.0, self.room2)):
			with self.subTest(channel=channel):
				res = self.net(channel=channel, room=room)
				api.add_folio_payment(guest_folio(res.name), "Card", 2 * rate, reference="UT HR531b")
				with patch.object(frappe, "in_test", False):  # with its history, as outside the tests
					self.modify(res, 3, rate, ptype="credit_card", channel=channel)
				self.assertEqual(cp.card_due(res.name), rate)
				row = self.listed(res.name)  # whose the payment was is asked first (D-HR-169)
				self.assertEqual((row["collector"], row["state"], row["amount"]), (cp.VIRTUAL_CARD, "ask", None))
				self.answer(res.name, True)
				row = self.listed(res.name)
				self.assertEqual((row["collector"], row["amount"]), (cp.VIRTUAL_CARD, rate))

	def test_n34_the_no_show_window_gives_the_card_what_was_charged_to_it_without_its_mark(self):  # HR-531b
		from kamra import night_audit
		for channel, charged, card in (("Booking.com", 250, 125.0), ("Despegar", 200, 100.0)):
			for action in ("Keep as forfeited deposit", "Refund"):
				with self.subTest(channel=channel, action=action):
					frappe.db.savepoint("ut_n34")
					res = self.net(channel=channel)
					api.record_advance(res.name, 40, "Cash", reference="UT HR531b")
					api.record_advance(res.name, charged, "Card", reference="UT HR531b")
					self.assertEqual(len(night_audit.no_show_preview(res.name)["ask"]), 1)  # whose it was, first (D-HR-169)
					self.answer(res.name, True)
					pre = night_audit.no_show_preview(res.name)
					out = night_audit.eod_mark_no_show(res.name)
					self.assertEqual((pre["card_after"], pre["credit_after"], pre["owes_after"]), (card, 40.0, 0.0))
					self.assertEqual((out["card"], out["credit"], out["owes"]), (card, 40.0, 0.0))
					self.says(res, card + 40, {"card": card, "guest": 40.0}, 40.0)
					night_audit.settle_no_show_credit(res.name, action, "UT", mode="Cash")
					folio = frappe.get_doc("Folio", guest_folio(res.name))
					paid = next(p.name for p in folio.payments if p.mode == "Card" and p.amount > 0)
					# what goes back to the card is set against its payment, and only the guest's is kept
					self.assertEqual([-p.amount for p in folio.payments if p.refund_of == paid], [card])
					self.assertEqual(float(folio.balance), 0.0)
					self.assertIsNone(self.listed(res.name))
					frappe.db.rollback(save_point="ut_n34")

	def test_n35_without_a_virtual_card_the_letter_keeps_what_the_group_still_owes(self):  # HR-531b
		res, other = (self.book("property", "bank_transfer", 30, rate=125) for _ in range(2))
		self.assertNotEqual(res.ota_collect, cp.VIRTUAL_CARD)
		api.record_advance(res.name, 250, "Card", reference="UT HR531b")
		api.record_advance(res.name, 40, "Cash", reference="UT HR531b")
		group = frappe.get_doc({"doctype": "Group Booking", "property": PROP, "group_name": "UT HR531b",
			"status": "Confirmed"}).insert(ignore_permissions=True, ignore_mandatory=True).name
		for r in (res, other):
			frappe.db.set_value("Reservation", r.name, "group_booking", group)
		res = self.cancel(frappe.get_doc("Reservation", res.name))
		self.assertEqual(self.collection(res.name)["guest_refund"], 250.0)
		self.assertEqual(self.letter(res), (290.0, 250.0))
		api.record_advance(other.name, 250, "Cash", reference="UT HR531b")  # and all of it once it owes nothing
		self.assertEqual(self.collection(res.name)["guest_refund"], 290.0)
		self.assertEqual(self.letter(res), (290.0, 290.0))

	def give_back(self, res, amount):
		folio = frappe.get_doc("Folio", guest_folio(res.name))
		row = next(p.name for p in reversed(folio.payments) if cp.is_virtual_card_payment(p))
		api.refund_folio_payment(folio.name, amount=amount, payment_row=row, reason="UT")

	def test_n12_a_card_given_back_whole_is_asked_for_all_of_its_part_again(self):  # HR-513
		from kamra.folio import post_allowance
		res = self.net(room=self.room)
		self.charge_card(res, 200)
		api.add_folio_charge(guest_folio(res.name), "Misc", "Parking", 30)
		post_allowance(guest_folio(res.name), 30, "UT no space")
		self.give_back(res, 200)
		self.assertEqual((cp.card_due(res.name), api.stay_due(res.name)), (200.0, 200.0))
		self.charge_card(res, 150)
		self.assertEqual((cp.card_due(res.name), api.stay_due(res.name)), (50.0, 50.0))
		self.charge_card(res, 50)
		self.leaves_even(res, 250.0)

	def test_n13_a_charge_typed_for_more_and_put_right_is_as_the_right_one(self):  # HR-513
		from kamra.folio import post_allowance
		for i, (typed, back) in enumerate(((210, (10,)), (203.5, (3.5,)), (212, (6, 6)))):
			with self.subTest(typed):
				res = self.net(room=make_room(PROP, self.rt, f"37{i}"))
				self.charge_card(res, typed)
				for amount in back:
					self.give_back(res, amount)
				self.assertEqual((cp.card_due(res.name), self.fees(res)), (0.0, 50.0))
				self.leaves_even(res, 250.0)
		# given back for an allowance, posted after it: the card had brought all of it
		for i, (brings, fee) in enumerate(((210, 40.0), (200, 50.0))):
			with self.subTest(brings=brings):
				res = self.net(room=make_room(PROP, self.rt, f"36{i}"))
				self.charge_card(res, brings)
				self.give_back(res, 10)
				post_allowance(guest_folio(res.name), 10, "UT noise")
				self.assertEqual((cp.card_due(res.name), self.fees(res)), (0.0, fee))
				self.leaves_even(res, 240.0)

	def test_n14_a_night_of_a_long_stay_is_asked_for_or_given_back(self):  # HR-513
		for i, (nights, now, brings, arrive_in) in enumerate((
				(16, 17, 1600, 0), (20, 19, 2000, 0), (16, 17, 1600, 1), (16, 17, 1595, 0))):
			with self.subTest(nights=nights, now=now, brings=brings, arrive_in=arrive_in):
				room = make_room(PROP, self.rt, f"35{i}")
				res = self.net(nights=nights, arrive_in=arrive_in, room=None if arrive_in else room)
				(self.charge_advance if arrive_in else self.charge_card)(res, brings)
				self.assertEqual((cp.card_due(res.name), self.collection(res.name)["card_fee"]),
				                 (0.0, 125.0 * nights - brings))
				self.modify(res, now, 100, ptype="credit_card", channel="Despegar")
				if not arrive_in:
					self.assertEqual(self.fees(res), 25.0 * now)
				self.assertEqual(cp.card_due(res.name), max(0.0, 100.0 * now - brings))
				# its notes change: the nights that card was charged for are still the others
				self.modify(res, now, 100, ptype="credit_card", channel="Despegar")
				if now > nights:
					(self.charge_advance if arrive_in else self.charge_card)(res, cp.card_due(res.name))
				else:
					(refund,) = checkout.checkout_context(res.name)["refunds"]
					self.assertEqual((refund["kind"], refund["amount"]), ("virtual_card", brings - 100.0 * now))
					self.give_back(res, refund["amount"])
				self.assertEqual((cp.card_due(res.name), self.collection(res.name)["card_fee"]), (0.0, 25.0 * now))
				if not arrive_in:
					self.leaves_even(res, 125.0 * now)
		# back to the nights it was charged for: that was all of it
		res = self.net(nights=16, room=self.room)
		self.charge_card(res, 1595)
		for nights in (17, 16):
			self.modify(res, nights, 100, ptype="credit_card", channel="Despegar")
		self.assertEqual((cp.card_due(res.name), self.fees(res)), (0.0, 405.0))
		self.leaves_even(res, 2000.0)

	def test_n15_an_extra_goes_by_link_when_the_card_was_charged_without_its_mark(self):  # HR-513
		frappe.get_doc({"doctype": "Payment Gateway Settings", "property": PROP, "gateway": "Razorpay", "enabled": 1,
		                "test_mode": 1}).insert(ignore_permissions=True)

		def links(res):
			return [x["amount"] for x in api._open_stay_links(res.name)]

		def void_last(folio):
			with patch.object(frappe, "enqueue") as queue:
				api.void_folio_charge(folio, frappe.get_doc("Folio", folio).charges[-1].name, "UT not taken")
			jobs = [c.kwargs["folio"] for c in queue.call_args_list if c.args[:1] == ("kamra.payments.close_links_over",)]
			for job in jobs:
				payments.close_links_over(job)
			return jobs
		for channel, card, room in (("Booking.com", 250, self.room), ("Despegar", 200, self.room2)):
			with self.subTest(channel):
				res = self.net(channel=channel, room=room)
				folio = guest_folio(res.name)
				api.add_folio_charge(folio, "Misc", "Parking", 30)
				self.assertRaisesRegex(frappe.ValidationError, "to the virtual card", api.folio_payment_link, folio, 31)
				api.add_folio_payment(folio, "Card", 20, reference="UT HR513")  # the guest's own: the card is not charged
				self.assertRaisesRegex(frappe.ValidationError, "to the virtual card", api.folio_payment_link, folio, 11)
				api.add_folio_charge(folio, "Misc", "Transfer", 20)
				api.add_folio_payment(folio, "Card", card, reference="UT HR513")  # the card's, without its mark
				self.assertEqual(api.folio_invoice(folio)["stay"]["guest_due"], 30.0)
				self.assertRaisesRegex(frappe.ValidationError, "left to pay", api.folio_payment_link, folio, 31)
				api.folio_payment_link(folio, 30)
				self.assertEqual(links(res), [30.0])
				# what it was sent for is taken off: so is the link
				self.assertEqual((void_last(folio), links(res)), ([folio], []))
				# one for what is still owed stands
				api.folio_payment_link(folio, 10)
				api.add_folio_charge(folio, "Misc", "Transfer", 20)
				self.assertEqual((void_last(folio), links(res)), ([folio], [10.0]))

	def test_n19_what_the_guest_pays_over_their_own_is_not_the_cards(self):  # HR-513c
		# the card still has 250 to pay, or 200 without Despegar's 20%
		for i, (channel, extra, mode, amount, key) in enumerate((
				("Booking.com", 170, "Cash", 250, None), ("Booking.com", 170, "Bank Transfer", 250, None),
				("Booking.com", 170, "Card", 250, payments.gateway_payment_key("UT-HR513c")),
				("Despegar", 190, "Card", 205, None))):
			with self.subTest(channel=channel, mode=mode, key=key):
				res = self.net(channel=channel, room=make_room(PROP, self.rt, f"36{i}"))
				folio = guest_folio(res.name)
				api.add_folio_charge(folio, "Misc", "UT extra", extra)
				self.assertEqual(api.folio_invoice(folio)["stay"]["guest_due"], extra)
				api.add_folio_payment(folio, mode, amount, reference="UT HR513c", idempotency_key=key)
				self.assertEqual((api.folio_invoice(folio)["stay"]["guest_due"], cp.card_due(res.name)),
				                 (0.0, 200.0 if channel == "Despegar" else 250.0))

	def test_n20_a_link_paid_as_it_is_annulled_says_only_what_is_over(self):  # HR-513c
		frappe.get_doc({"doctype": "Payment Gateway Settings", "property": PROP, "gateway": "Razorpay", "enabled": 1,
		                "test_mode": 1}).insert(ignore_permissions=True)
		res = self.net(channel="Booking.com", room=self.room)
		folio = guest_folio(res.name)
		for extra in (50, 30):
			api.add_folio_charge(folio, "Misc", "UT extra", extra)
		api.folio_payment_link(folio, 80)
		api.void_folio_charge(folio, frappe.get_doc("Folio", folio).charges[-1].name, "UT not taken")
		with patch.object(payments, "annul_link", side_effect=payments.LinkAlreadyPaid("paid")):
			payments.close_links_over(folio)
		said = frappe.get_all("Comment", filters={"reference_name": res.name, "content": ("like", "%already paid%")},
		                      pluck="content")
		self.assertEqual(len(said), 1)
		self.assertRegex(said[0], r"give \D*30(\.00)? back")

	# --- o. the guest pays the hotel what Despegar sends: the price without its 16% (HR-507d) ---

	def at_hotel(self, nights=5, arrive_in=0, room=None):
		"""250 a night sold by Despegar, 210 of them to collect here; in house with `room`."""
		res = self.book("property", "credit_card", arrive_in, nights=nights, rate=210, channel="Despegar")
		if room:
			api.check_in(res.name, room=room)
			self.same_day(res.name)
		return frappe.get_doc("Reservation", res.name)

	def priced(self, res):
		"""(price, what its nights add up to, commission, what is left to take, the platform's line)"""
		res = frappe.get_doc("Reservation", res.name)
		return (float(res.amount_after_tax), sum(float(n.rate) for n in res.night_rates), float(res.commission_amount),
		        api._stay_balance(res.name)["due"], self.fees(res))

	def test_o1_the_price_and_the_commission_come_out_of_what_the_hotel_is_paid(self):
		self.tills_on()
		cashier.open_session(PROP, 0)
		frappe.db.set_value("Property", PROP, "deposit_pct", 100)
		frappe.clear_document_cache("Property", PROP)
		res = self.at_hotel(arrive_in=1)
		self.assertEqual(self.priced(res), (1250.0, 1250.0, 200.0, 1050.0, 0))
		self.assertEqual((api._deposit_state(res)["due"], self.listed(res.name)["amount"]), (1050.0, 1050.0))
		res = self.at_hotel(room=self.room)
		self.assertEqual(self.priced(res), (1250.0, 1250.0, 200.0, 1050.0, 200.0))
		c, row = self.collection(res.name), self.listed(res.name)
		self.assertEqual((c["collector"], c["state"], c["due"], c["card_fee"]), ("Hotel", "to_collect", 1050.0, 200.0))
		self.assertEqual((row["collector"], row["amount"]), ("Hotel", 1050.0))
		ctx = checkout.checkout_context(res.name)
		self.assertEqual((ctx["virtual_card"], [x["amount"] for x in ctx["collect"]]), (None, [1050.0]))
		api.early_departure(res.name, "Flight changed", fee="All Nights")
		api.add_folio_payment(guest_folio(res.name), "Card", 1050, reference="UT HR507")
		self.leaves_even(res, 1250.0)
		# cents: the nights add up to the price, and the hotel asks for what it was sent
		res = self.book("property", "credit_card", 3, nights=3, rate=159.28, channel="Despegar")
		total, nights, fee, due, _line = self.priced(res)
		self.assertEqual((round(nights, 2), due, round(total - fee, 2)), (total, 477.84, 477.84))

	def test_o2_the_platform_changes_the_nights_or_who_collects_with_the_guest_in_house(self):
		res = self.at_hotel(room=self.room)
		for nights, rate, collect, ptype, seen in (
				(6, 210, "property", "credit_card", (1500.0, 1500.0, 240.0, 1260.0, 240.0)),
				(4, 210, "property", "credit_card", (1000.0, 1000.0, 160.0, 840.0, 160.0)),
				(4, 200, "ota", "credit_card", (1000.0, 1000.0, 200.0, 800.0, 200.0)),
				(4, 210, "property", "credit_card", (1000.0, 1000.0, 160.0, 840.0, 160.0))):
			with self.subTest(nights=nights, collect=collect):
				self.modify(res, nights, rate, collect=collect, ptype=ptype, channel="Despegar")
				self.assertEqual(self.priced(res), seen)
		# another % for the agent does not move what was sold
		self.agent(20, 18)
		self.modify(res, 4, 210, collect="property", ptype="credit_card", channel="Despegar")
		self.assertEqual(self.priced(res), seen)
		# in another currency its price stays, and so does what the platform kept of it
		self.currency = "EUR" if self.currency != "EUR" else "USD"
		self.modify(res, 4, 150, collect="property", ptype="credit_card", channel="Despegar")
		self.assertEqual(self.priced(res), seen)

	def test_o3_one_that_does_not_come_owes_the_hotel_its_part_of_the_fee(self):
		from kamra.night_audit import eod_mark_no_show
		for charge, fee, kept, owed in (("First Night", 250.0, 40.0, 210.0), ("Full Stay", 1250.0, 200.0, 1050.0)):
			frappe.db.set_value("Property", PROP, {"no_show_charge": charge, "cancellation_fee": charge})
			frappe.clear_document_cache("Property", PROP)
			for how in ("no show", "late", "late, paid"):
				with self.subTest(charge=charge, how=how):
					res = self.at_hotel(arrive_in=0 if how == "no show" else 3)
					if how == "no show":
						eod_mark_no_show(res.name)
					else:
						if how == "late, paid":
							api.record_advance(res.name, 1050, "Cash")
						res.db_set("ota_free_cancel_until", add_days(self.today, -1), update_modified=False)
						self.cancel(res, ota_name="Despegar")
					paid = 1050.0 if how == "late, paid" else 0.0
					row = frappe.db.get_value("Folio", guest_folio(res.name), ["grand_total", "balance"], as_dict=True)
					self.assertEqual((float(row.grand_total), self.fees(res), round(float(row.balance), 2)),
					                 (fee, kept, owed - paid))
					self.assertEqual((self.collection(res.name)["due"], self.collection(res.name)["refund"]),
					                 (owed - paid, max(0.0, paid - owed)))
		# the fee comes off: so does what the platform had paid of it
		folio = guest_folio(res.name)
		api.void_folio_charge(folio, frappe.db.get_value("Folio Charge", {"parent": folio}, "name"), reason="UT waived")
		self.assertEqual((self.fees(res), self.collection(res.name)["refund"]), (0, 1050.0))
		# what the platform charges for it is the hotel's part too
		res = self.cancel(self.at_hotel(arrive_in=3), "210.00", ota_name="Despegar")
		self.assertEqual((float(res.cancellation_fee), self.collection(res.name)["due"]), (250.0, 210.0))
		# in time: nothing is owed, and no bill is opened to say so
		res = self.cancel(self.at_hotel(arrive_in=20), ota_name="Despegar")
		self.assertEqual((res.status, frappe.db.exists("Folio", {"reservation": res.name})), ("Cancelled", None))

	def test_o4_the_desk_shortens_it_and_the_hotel_gives_back_only_what_it_took(self):
		res = self.at_hotel(nights=10, room=self.room)
		api.add_folio_payment(guest_folio(res.name), "Card", 2100, reference="UT HR507")
		day = getdate(res.check_in_date)
		api.amend_stay(res.name, str(day), str(add_days(day, 1)), confirm_price=1)
		self.assertEqual(self.fees(res), 250.0)
		self.assertEqual([x["amount"] for x in checkout.checkout_context(res.name)["refunds"]], [2100.0])
		self.assertEqual(checkout.checkout_context(res.name)["blockers"][0]["code"], "refund")

	def test_o5_one_from_before_stays_as_it_was_until_its_message_comes_again(self):
		self.agent(0, 0)
		old = self.at_hotel(arrive_in=3)
		gone = self.at_hotel(arrive_in=6)
		self.agent(20, 16)
		for res in (old, gone):
			res.db_set("commission_amount", 210, update_modified=False)
		self.assertEqual((self.priced(old), self.collection(old.name)["card_fee"]), ((1050.0, 1050.0, 210.0, 1050.0, 0), 0.0))
		self.modify(old, 5, 210, collect="property", ptype="credit_card", channel="Despegar")
		self.assertEqual(self.priced(old), (1250.0, 1250.0, 200.0, 1050.0, 0))
		# one that ended before keeps the bill it had
		gone.db_set("status", "Checked Out", update_modified=False)
		e = {"event": "modify", "channel": "Despegar", "total": 1050, "payment_collect": "property"}
		self.assertEqual(cm._at_sale_price(self.conn, e, gone), e)

	def test_o6_a_group_or_a_company_never_pays_again_what_the_guest_paid_the_platform(self):
		from kamra.folio import own_company_pays, paid_by_group
		res = self.at_hotel(arrive_in=3)
		group = frappe.get_doc({"doctype": "Group Booking", "property": PROP, "group_name": "UT HR507", "status": "Confirmed",
		                        "check_in_date": res.check_in_date, "check_out_date": res.check_out_date,
		                        "bill_pays_rooms": 1}).insert(ignore_permissions=True).name
		company = frappe.get_doc({"doctype": "Corporate Account", "company_name": "UT HR507", "property": PROP,
		                          "credit_allowed": 1}).insert(ignore_permissions=True).name
		frappe.db.set_value("Reservation", res.name, {"group_booking": group, "company": company})
		res = frappe.get_doc("Reservation", res.name)
		self.assertEqual((paid_by_group(res), own_company_pays(res, "Room")), (False, False))
		self.assertEqual(api._stay_balance(res.name)["due"], 1050.0)

	def test_o7_the_desk_is_told_when_the_price_is_not_the_hotel_s(self):
		# 1000 a night here: 840 from the guest, 800 from the card
		for i, (collect, rate, told) in enumerate((("property", 840, 0), ("ota", 800, 0), ("property", 855, 0),
		                                           ("ota", 1000, 1), ("property", 800, 1))):
			with self.subTest(collect=collect, rate=rate):
				res = self.book(collect, "credit_card", 10 + 3 * i, rate=rate, channel="Despegar")
				self.assertEqual(len([x for x in self.told(res) if "was selling those nights at" in x]), told)
		res = self.book("property", "credit_card", 40, rate=500)  # what Booking sends is its price
		self.assertEqual(self.told(res), [])

	def test_o8_the_whole_price_when_the_platform_does_not_take_its_commission_first(self):
		self.agent(20, 16, first=0)
		whole = self.book("property", "credit_card", 0, nights=5, rate=250, channel="Despegar")
		self.assertEqual((self.priced(whole), self.collection(whole.name)["card_fee"]),
		                 ((1250.0, 1250.0, 200.0, 1250.0, 0), 0.0))
		later = self.book("property", "credit_card", 3, nights=5, rate=250, channel="Despegar")
		# its virtual card always comes without it
		card = self.book("ota", "credit_card", 6, nights=5, rate=200, channel="Despegar")
		self.assertEqual(self.priced(card), (1250.0, 1250.0, 250.0, 1000.0, 0))
		# what the platform charges for a late cancellation is the whole of it too
		late = self.cancel(self.book("property", "credit_card", 9, nights=5, rate=250, channel="Despegar"), "250.00",
		                   ota_name="Despegar")
		self.assertEqual((float(late.cancellation_fee), self.collection(late.name)["due"]), (250.0, 250.0))
		# sold that way, it stays so whatever the agent says later
		self.agent(20, 18, first=1)
		self.modify(later, 4, 250, collect="property", ptype="credit_card", channel="Despegar")
		self.assertEqual(self.priced(later), (1000.0, 1000.0, 160.0, 1000.0, 0))
		api.check_in(whole.name, room=self.room)
		self.same_day(whole.name)
		self.modify(whole, 4, 250, collect="property", ptype="credit_card", channel="Despegar")
		self.assertEqual(self.priced(whole), (1000.0, 1000.0, 160.0, 1000.0, 0))
		# the card and back, in house
		self.modify(whole, 4, 200, collect="ota", ptype="credit_card", channel="Despegar")
		self.assertEqual(self.priced(whole), (1000.0, 1000.0, 200.0, 800.0, 200.0))
		self.modify(whole, 4, 250, collect="property", ptype="credit_card", channel="Despegar")
		self.assertEqual(self.priced(whole)[0::3], (1000.0, 1000.0))
		self.assertEqual(self.fees(whole), 0)
		api.early_departure(whole.name, "Flight changed", fee="All Nights")
		api.add_folio_payment(guest_folio(whole.name), "Card", 1000, reference="UT HR507")
		self.leaves_even(whole, 1000.0)

	def test_o9_one_sold_without_the_commission_stays_so_when_the_platform_stops_taking_it(self):
		res = self.at_hotel(arrive_in=3)
		self.agent(20, 16, first=0)
		self.modify(res, 6, 210, collect="property", ptype="credit_card", channel="Despegar")
		self.assertEqual(self.priced(res), (1500.0, 1500.0, 240.0, 1260.0, 0))

	def test_o10_the_desk_is_told_when_a_whole_price_is_not_the_hotel_s(self):
		self.agent(20, 16, first=0)
		for i, (rate, told) in enumerate(((1000, 0), (840, 1))):  # 1000 a night here
			with self.subTest(rate=rate):
				res = self.book("property", "credit_card", 10 + 3 * i, rate=rate, channel="Despegar")
				self.assertEqual(len([x for x in self.told(res) if "was selling those nights at" in x]), told)

	def test_o11_the_desk_is_told_when_a_change_brings_a_price_that_is_not_the_hotel_s(self):
		# 1000 a night here: 840 from the guest
		res = self.book("property", "credit_card", 10, rate=840, channel="Despegar")
		told = lambda: len([x for x in self.told(res) if "was selling those nights at" in x])  # noqa: E731
		for nights, rate, seen in ((3, 840, 0), (3, 1000, 1), (3, 1000, 1), (3, 800, 2), (4, 840, 2), (4, 840, 2)):
			with self.subTest(nights=nights, rate=rate):
				self.modify(res, nights, rate, collect="property", ptype="credit_card", channel="Despegar")
				self.assertEqual(told(), seen)
		# one already so, whose change is not of its price
		self.agent(20, 16, first=0)
		res = self.book("property", "credit_card", 20, rate=840, channel="Despegar")
		self.assertEqual(told(), 1)
		self.modify(res, 2, 840, collect="property", ptype="credit_card", channel="Despegar")
		self.assertEqual(told(), 1)

	# --- d. the no-show fee ---------------------------------------------------

	def test_d_a_no_show_the_hotel_collects_is_charged(self):
		pol = no_show.policy(PROP)
		res = frappe._dict(source="OTA", ota_ref="X1", channel="Booking.com")
		for collector, fee in (("Hotel", "charge"), ("Virtual card", "charge"), ("OTA", "waived"),
		                       ("", "waived")):
			with self.subTest(collector=collector):
				self.assertEqual(no_show.fee_decision(frappe._dict(res, ota_collect=collector), pol).fee, fee)

	# --- e. a cancel from Channex ---------------------------------------------

	def test_e_a_channel_cancel_follows_who_collects(self):
		before = self.vouchers()
		# the platform collected: no fee, though the hotel's own window would charge (3 < 5 days)
		platform = self.cancel(self.book("ota", "bank_transfer", 3))
		self.assertEqual((platform.status, float(platform.cancellation_fee)), ("Cancelled", 0.0))
		# the measured 22-12 case: 5 days out is free in Kamra's window, the channel already charges
		late = self.book("property", "credit_card", 5)
		late.db_set("ota_free_cancel_until", add_days(self.today, -1), update_modified=False)
		late = self.cancel(late)
		self.assertGreater(float(late.cancellation_fee), 0)
		# still free on the channel's policy today, though inside the hotel's window
		in_time = self.book("property", "credit_card", 3)
		in_time.db_set("ota_free_cancel_until", self.today, update_modified=False)
		in_time = self.cancel(in_time)
		self.assertEqual((in_time.status, float(in_time.cancellation_fee)), ("Cancelled", 0.0))
		self.assertEqual(self.vouchers(), before)

	def paid_and_late(self, collect="property"):
		"""Paid in full, and the free cancellation ended yesterday: 1000, all charged by the hotel's policy."""
		frappe.db.set_value("Property", PROP, "cancellation_fee", "Full Stay")
		frappe.clear_document_cache("Property", PROP)
		res = self.book(collect, "credit_card", 3)
		api.record_advance(res.name, 1000, mode="Cash")
		res.db_set("ota_free_cancel_until", add_days(self.today, -1), update_modified=False)
		return res

	def told(self, res):
		return frappe.get_all("Comment", {"reference_doctype": "Reservation", "reference_name": res.name,
		                                  "comment_type": "Comment"}, pluck="content")

	def test_e2_the_fee_the_platform_says_is_the_one_charged(self):  # HR-466
		for said, fee, owed in (("0.00", 0.0, 1000.0), ("400.00", 400.0, 600.0), ("1000.00", 1000.0, 0.0),
		                        ("1500.00", 1000.0, 0.0), (None, 1000.0, 0.0)):
			with self.subTest(said=said):
				res = self.cancel(self.paid_and_late(), said)
				self.assertEqual((res.status, float(res.cancellation_fee)), ("Cancelled", fee))
				# to the end: the folio, the drawer and the list of what is to give back
				row = self.listed(res.name)
				self.assertEqual(self.collection(res.name)["refund"], owed)
				self.assertEqual((row["state"], row["amount"]) if row else None, ("refund", owed) if owed else None)
				if owed:
					api.refund_folio_payment(guest_folio(res.name), owed, "Cash", "Cancelled")
				self.assertEqual(float(frappe.db.get_value("Folio", guest_folio(res.name), "balance")), 0.0)
				self.assertEqual(self.told(res), [])
		# the platform's virtual card too: the hotel charged it
		self.assertEqual(float(self.cancel(self.paid_and_late("ota"), "0.00").cancellation_fee), 0.0)
		# and what it charges though the hotel's own window was still free
		free = self.book("property", "credit_card", 30)
		self.assertEqual(float(self.cancel(free, "500.00").cancellation_fee), 500.0)

	def test_e3_the_platforms_fee_never_touches_what_the_platform_collected(self):  # HR-466
		res = self.cancel(self.book("ota", "bank_transfer", 3), "400.00")
		self.assertEqual((res.status, float(res.cancellation_fee)), ("Cancelled", 0.0))

	def test_e4_an_unclear_fee_keeps_the_hotels_policy_and_rings_the_bell(self):  # HR-466
		for rev in ({"fee": "waived"}, {"fee": "-1"}, {"amount": "0.00"}, {"fee": "400.00", "currency": "XTS"}):
			with self.subTest(rev=rev):
				res = self.cancel(self.paid_and_late(), **rev)
				self.assertEqual(float(res.cancellation_fee), 1000.0)
				self.assertEqual(len(self.told(res)), 1)

	def test_e5_a_fee_waived_after_the_cancellation_is_told_to_the_desk_once(self):  # HR-466
		res = self.cancel(self.paid_and_late(), "1000.00")
		self.cancel(res, "1000.00")  # sent again: nothing new
		self.assertEqual(self.told(res), [])
		self.assertEqual(float(self.cancel(res, "0.00").cancellation_fee), 1000.0)
		self.assertEqual(len(self.told(res)), 1)

	def test_e6_the_rooms_of_one_booking_never_pay_more_than_the_platform_says(self):  # HR-461
		# the desk cancelled one of two rooms and charged 1000; then the platform cancels the booking
		for said, second, told in (("500.00", 0.0, 1), ("1400.00", 400.0, 0)):
			with self.subTest(said=said):
				one, two = self.paid_and_late(), self.paid_and_late()
				ref = "UT-" + frappe.generate_hash(length=8)
				for i, res in enumerate((one, two)):
					res.db_set("ota_ref", f"{ref}-{i}", update_modified=False)
				api.cancel_reservation(one.name)
				self.cancel(frappe._dict(name=two.name, ota_ref=ref), said)
				self.assertEqual([float(frappe.db.get_value("Reservation", r.name, "cancellation_fee"))
				                  for r in (one, two)], [1000.0, second])
				self.assertEqual((len(self.told(one)), len(self.told(two))), (told, 0))

	# --- f. a paid booking cancelled in time is refunded from the folio -------

	def test_m6_the_platform_never_pays_for_a_night_the_hotel_added(self):  # HR-451
		frappe.db.set_value("Property", PROP, "whole_price_follows_dates", 1)
		res = self.in_house(2)
		res.reload()
		res.check_out_date = add_days(res.check_out_date, 1)
		res.save(ignore_permissions=True)
		self.assertGreater(float(res.amount_after_tax), 1000.0)
		sent = frappe._dict(ota_ref=res.ota_ref, check_in_date=res.check_in_date)
		self.modify(sent, 2, 500)  # the platform says nothing new
		self.assertEqual(frappe.db.get_value("Reservation", res.name, "nights"), 3)
		self.assertEqual([r.amount for r in self.all_ota_lines(res.name)], [1000.0])

	def test_m7_leaving_early_never_gives_back_what_the_platform_took(self):  # HR-448
		# the hotel charges nothing for unused nights: that is for the money it took itself
		set_setting(PROP, "early_departure_fee", "None")
		res = self.in_house(4)
		ctx = checkout.checkout_context(res.name)
		self.assertEqual((ctx["refunds"], ctx["totals"]["refund_due"]), ([], 0.0))
		self.assertNotIn("early_departure", [b["code"] for b in ctx["blockers"]])
		plan = ctx["early_departure"]
		self.assertEqual((plan["platform"], plan["platform_until"], plan["only_platform"]),
		                 ("Booking.com", str(res.check_out_date), True))
		with self.assertRaises(frappe.ValidationError):
			api.early_departure(res.name, "Flight changed", fee="None")  # nor by waiving it
		api.check_out(res.name)
		self.assertEqual(frappe.db.get_value("Reservation", res.name, "status"), "Checked Out")
		self.settles_even(res.name)
		self.assertEqual([(r.payment_kind, r.amount) for r in self.ota_lines(res.name)], [("Payment", 2000.0)])

	def test_m8_leaving_early_gives_back_only_the_nights_the_hotel_added(self):  # HR-448
		set_setting(PROP, "early_departure_fee", "None")
		frappe.db.set_value("Property", PROP, "whole_price_follows_dates", 1)
		# kept=False: from before what the platform sent was kept
		for kept, ptype in ((True, "bank_transfer"), (False, "bank_transfer"), (True, "credit_card")):
			with self.subTest(kept=kept, ptype=ptype):
				res = self.book("ota", ptype, 0, nights=2, rate=500)
				if not kept:
					res.db_set("ota_sent", None, update_modified=False)
				sold_until = str(res.check_out_date)
				if ptype == "credit_card":  # its virtual card, charged by the hotel, with the card's mark
					api.record_advance(res.name, 1000, "Card", reference="UT HR448",
					                   idempotency_key=f"{cp.VIRTUAL_CARD_KEY}ut:{res.name}")
				api.check_in(res.name, room=self.room if kept else self.room2)
				res.reload()
				res.check_out_date = add_days(res.check_out_date, 2)
				res.save(ignore_permissions=True, ignore_version=False)
				here = round(float(res.amount_after_tax) - 1000.0, 2)
				self.assertGreater(here, 0)
				folio = guest_folio(res.name)
				api.add_folio_payment(folio, "Cash", here, reference="UT HR448")
				plan = checkout.checkout_context(res.name)["early_departure"]
				self.assertEqual((plan["new_check_out"], plan["unused_nights"], plan["only_platform"]),
				                 (sold_until, 2, False))
				api.early_departure(res.name, "Flight changed")
				ctx = checkout.checkout_context(res.name)
				# to the guest, by what the guest paid with: never the platform's card
				self.assertEqual([(r["amount"], r["mode"]) for r in ctx["refunds"]], [(here, "Cash")])
				api.refund_folio_payment(folio, here, "Cash", "Nights not used")
				api.check_out(res.name)
				self.settles_even(res.name)
				self.assertEqual(sum(r.amount for r in self.all_ota_lines(res.name)),
				                 1000.0 if ptype == "bank_transfer" else 0.0)

	def test_m9_new_dates_never_take_off_the_nights_paid_to_the_platform(self):  # HR-448
		set_setting(PROP, "early_departure_fee", "None")
		for ptype, room in (("bank_transfer", self.room), ("credit_card", self.room2)):
			with self.subTest(ptype):
				res = self.book("ota", ptype, 0, nights=4, rate=100)
				if ptype == "credit_card":  # its virtual card, with the card's mark
					api.record_advance(res.name, 400, "Card", reference="UT HR448",
					                   idempotency_key=f"{cp.VIRTUAL_CARD_KEY}ut:{res.name}")
				api.check_in(res.name, room=room)
				ci, co = str(res.check_in_date), str(res.check_out_date)
				for change in (lambda co: api.amend_stay_preview(res.name, ci, co),  # noqa: B023 -- called here
				               lambda co: api.amend_stay(res.name, ci, co, confirm_price=1)):  # noqa: B023
					with self.assertRaisesRegex(frappe.ValidationError, "use Check out"):
						change(str(add_days(ci, 1)))
				# longer, and back to what the platform sold, as always
				api.amend_stay(res.name, ci, str(add_days(co, 1)), confirm_price=1)
				api.amend_stay(res.name, ci, co, confirm_price=1)
				self.assertEqual(float(frappe.db.get_value("Reservation", res.name, "amount_after_tax")), 400.0)
				# who leaves before is checked out: nothing to give back and the room is free
				tonight = (PROP, self.rt, str(add_days(ci, 1)), co)
				self.assertNotIn(room, [r["name"] for r in api.available_rooms(*tonight)])
				ctx = checkout.checkout_context(res.name)
				self.assertTrue(ctx["early_departure"]["only_platform"])
				self.assertEqual((ctx["refunds"], ctx["collect"], ctx["blockers"]), ([], [], []))
				api.check_out(res.name)
				self.settles_even(res.name)
				self.assertIn(room, [r["name"] for r in api.available_rooms(*tonight)])

	def test_m10_a_group_s_new_dates_neither(self):  # HR-448
		res = self.book("ota", "bank_transfer", 0, nights=4, rate=100)
		api.check_in(res.name, room=self.room)
		ci, co = str(res.check_in_date), str(res.check_out_date)
		group = frappe.get_doc({"doctype": "Group Booking", "property": PROP, "group_name": "UT Platform group",
		                        "check_in_date": ci, "check_out_date": co, "status": "Confirmed"}).insert(
			ignore_permissions=True).name
		frappe.db.set_value("Reservation", res.name, "group_booking", group)
		(row,) = api.group_amend_dates(group, ci, str(add_days(ci, 1)), confirm_price=1)["results"]
		self.assertFalse(row.get("amended"))
		self.assertEqual(str(frappe.db.get_value("Reservation", res.name, "check_out_date")), co)

	def test_m11_leaving_early_the_virtual_card_pays_every_night_the_platform_sold(self):  # HR-448e
		# Booking.com sold and took three nights: who leaves after the first owes the hotel nothing,
		# the card pays the three (the night slept and the early departure charge that stands for the others)
		from kamra.ledger import force_advance_bill
		frappe.db.set_value("Property", PROP, "whole_price_follows_dates", 1)
		for billed_ahead, room in ((False, self.room), (True, self.room2)):
			with self.subTest(billed_ahead=billed_ahead):
				res = self.book("ota", "credit_card", 0, nights=3, rate=100)
				api.check_in(res.name, room=room)
				if billed_ahead:
					force_advance_bill(res.name, "entire")
				api.early_departure(res.name, "Flight changed")
				self.assertEqual(float(frappe.db.get_value("Reservation", res.name, "amount_after_tax")), 100.0)
				ctx = checkout.checkout_context(res.name)
				self.assertEqual(ctx["totals"]["owed"], 300.0)
				card = [n["message"] for n in ctx["notices"] if n["code"] == "virtual_card"]
				self.assertEqual(len(card), 1)
				self.assertRegex(card[0], r"Charge \D*300\.00 to the virtual card")
				self.assertEqual(cp.card_due(res.name), 300.0)
				row = self.listed(res.name)
				self.assertEqual((row["collector"], row["amount"]), ("Virtual card", 300.0))
				api.add_folio_payment(guest_folio(res.name), "Card", 300, reference="UT HR448e",
				                      idempotency_key=f"{cp.VIRTUAL_CARD_KEY}ut:{res.name}")
				# charged: nothing left for the guest, nor to give back
				self.assertIsNone(self.listed(res.name))
				self.assertEqual(checkout.checkout_context(res.name)["refunds"], [])
				api.check_out(res.name)
				self.settles_even(res.name)

	def test_m12_the_night_the_hotel_added_goes_back_as_the_guest_paid_it(self):  # HR-448e
		# the virtual card charged by a card mode of the country's own (here UPI stands in for one)
		from unittest.mock import patch

		from kamra.localization import pack_for
		set_setting(PROP, "early_departure_fee", "None")
		frappe.db.set_value("Property", PROP, "whole_price_follows_dates", 1)
		res = self.book("ota", "credit_card", 0, nights=2, rate=1000)
		api.check_in(res.name, room=self.room)
		api.amend_stay(res.name, str(res.check_in_date), str(add_days(res.check_out_date, 1)), confirm_price=1)
		added = round(float(frappe.db.get_value("Reservation", res.name, "amount_after_tax")) - 2000.0, 2)
		self.assertTrue(0 < added < 2000)
		folio = guest_folio(res.name)
		api.add_folio_payment(folio, "Bank Transfer", added, reference="UT HR448e guest")
		with patch.object(pack_for(PROP), "CARD_PAYMENT_MODES", ["UPI"], create=True):
			api.add_folio_payment(folio, "UPI", 2000, reference="UT HR448e card",
			                      idempotency_key=f"{cp.VIRTUAL_CARD_KEY}ut:{folio}")
			api.early_departure(res.name, "Flight changed")
			ctx = checkout.checkout_context(res.name)
			self.assertEqual([(r["amount"], r["mode"]) for r in ctx["refunds"]], [(added, "Bank Transfer")])
			self.assertNotIn("goes back to that card", " ".join(n["message"] for n in ctx["notices"]))

	def test_m13_what_the_guest_paid_with_their_own_card_goes_back_to_them(self):  # HR-461f
		# the hotel added a night the guest paid with their own card at the desk, the virtual card paid
		# what the platform sold, and the guest leaves early: their money goes back to them, by their
		# mode, whichever was paid first and by whichever card mode (UPI stands in for one of the country)
		from unittest.mock import patch

		from kamra.localization import pack_for
		set_setting(PROP, "early_departure_fee", "None")
		frappe.db.set_value("Property", PROP, "whole_price_follows_dates", 1)
		for guest_mode, card_mode, guest_first in (("UPI", "UPI", True), ("UPI", "UPI", False), ("UPI", "Card", True)):
			with self.subTest(guest_mode=guest_mode, card_mode=card_mode, guest_first=guest_first):
				frappe.db.savepoint("ut_m13")
				with patch.object(pack_for(PROP), "CARD_PAYMENT_MODES", ["UPI"], create=True):
					res = self.book("ota", "credit_card", 0, nights=2, rate=1000)
					api.check_in(res.name, room=self.room)
					api.amend_stay(res.name, str(res.check_in_date), str(add_days(res.check_out_date, 1)),
					               confirm_price=1)
					added = round(float(frappe.db.get_value("Reservation", res.name, "amount_after_tax")) - 2000.0, 2)
					folio = guest_folio(res.name)
					pays = [(guest_mode, added, "UT guest"), (card_mode, 2000, "UT card")]
					for mode, amount, ref in pays if guest_first else pays[::-1]:  # the card's, with its mark
						api.add_folio_payment(folio, mode, amount, reference=ref, **(
							{"idempotency_key": f"{cp.VIRTUAL_CARD_KEY}ut:{folio}"} if ref == "UT card" else {}))
						if ref == "UT guest":  # asked whose card it was while the card is to charge (D-HR-169): the guest's
							self.answer(res.name, False)
					api.early_departure(res.name, "Flight changed")
					ctx = checkout.checkout_context(res.name)
					self.assertEqual([(r["kind"], r["amount"], r["mode"]) for r in ctx["refunds"]],
					                 [("folio", added, guest_mode)])
					self.assertNotIn("goes back to that card", " ".join(n["message"] for n in ctx["notices"]))
					# set against the guest's payment: their refund receipt cites it, not the charge to the card
					guest_row = next(p.name for p in frappe.get_doc("Folio", folio).payments if p.reference == "UT guest")
					self.assertEqual([r.get("payment_row") for r in ctx["refunds"]], [guest_row])
					r = ctx["refunds"][0]
					api.refund_folio_payment(folio, r["amount"], r["mode"], "UT back", payment_row=r["payment_row"])
					self.assertEqual([p.refund_of for p in frappe.get_doc("Folio", folio).payments if p.amount < 0],
					                 [guest_row])
				frappe.db.rollback(save_point="ut_m13")
				frappe.local.document_cache = {}

	def test_m14_what_check_out_took_for_the_virtual_card_is_the_card_s(self):  # HR-461f
		# check-out's own line for the card, by any mode, is the card's: what it took over what the platform
		# sold goes back to the card, with the notice; what the guest paid over, to the guest by their mode
		res = self.book("ota", "credit_card", 0, nights=2, rate=1000)
		api.check_in(res.name, room=self.room)
		ctx = checkout.checkout_context(res.name)
		self.assertEqual(ctx["virtual_card"]["amount"], 2000.0)
		self.assertIn(ctx["virtual_card"]["mode"], card_payment_modes(pack_for(PROP)))
		folio = guest_folio(res.name)
		api.add_folio_payment(folio, "UPI", 100, reference="UT guest")
		with self.from_before():
			api.add_folio_payment(folio, "Bank Transfer", 2500, reference="UT card",
			                      idempotency_key=f"{cp.VIRTUAL_CARD_KEY}ut:{folio}")
		ctx = checkout.checkout_context(res.name)
		self.assertEqual(sorted((r["kind"], r["amount"], r["mode"]) for r in ctx["refunds"]),
		                 [("folio", 100.0, "UPI"), ("virtual_card", 500.0, "Bank Transfer")])
		self.assertIn("goes back to that card", " ".join(n["message"] for n in ctx["notices"]))
		self.assertEqual([(p.mode, p.amount, p.card) for p in cp.paid_by_the_guest(
			frappe.get_doc("Reservation", res.name), frappe.get_doc("Folio", folio).payments)],
		                 [("UPI", 100.0, 0.0), ("Bank Transfer", 0.0, 2500.0)])

	def test_m15_the_virtual_card_pays_its_part_though_the_guest_paid_theirs_first(self):  # HR-461g
		# the hotel added a night the guest paid with their own card, and the virtual card is not charged yet:
		# check-out charges the card all the platform sold, and gives the guest back what they paid over
		# (C4 of LOTE 33: it asked the card for what was left, 2000 less the guest's night, and kept their money);
		# also when the guest paid more than the card's part: the bill is in their favour, the card still owes
		set_setting(PROP, "early_departure_fee", "None")
		frappe.db.set_value("Property", PROP, "whole_price_follows_dates", 1)
		rooms = (self.room, self.room2, make_room(PROP, self.rt, "382"))
		for (early, rate), room in zip(((False, 1000), (True, 1000), (True, 300)), rooms):
			with self.subTest(early=early, rate=rate):
				res = self.book("ota", "credit_card", 0, nights=2, rate=rate)
				sold = 2.0 * rate
				api.check_in(res.name, room=room)
				api.amend_stay(res.name, str(res.check_in_date), str(add_days(res.check_out_date, 1)), confirm_price=1)
				added = round(float(frappe.db.get_value("Reservation", res.name, "amount_after_tax")) - sold, 2)
				folio = guest_folio(res.name)
				api.add_folio_payment(folio, "Card", added, reference="UT guest")
				if early:
					api.early_departure(res.name, "Flight changed")
				self.assertEqual(cp.card_due(res.name), sold)
				row = self.listed(res.name)  # whose the payment was is asked first (D-HR-169): the guest's own card
				self.assertEqual((row["collector"], row["state"], row["amount"]), ("Virtual card", "ask", None))
				# till it is answered, on the booking: nothing proposed on the card, charged to it, nor given back
				ctx = checkout.checkout_context(res.name)
				self.assertEqual([b["message"] for b in ctx["blockers"] if b["code"] == "virtual_card_ask"],
				                 ["Answer first, on the booking, whose card the payment was."])
				self.assertEqual((ctx["virtual_card"], ctx["refunds"], ctx["actions"]["can_checkout"]), (None, [], False))
				self.assertEqual(api.folio_invoice(folio)["stay"]["virtual_card_due"], 0.0)
				self.assertRaisesRegex(frappe.ValidationError, "Answer first", api.add_folio_payments, [{
					"folio": folio, "mode": "Card", "amount": sold, "reference": "UT card",
					"idempotency_key": f"{cp.VIRTUAL_CARD_KEY}ut-asked{early}:{folio}"}])
				self.answer(res.name, False)
				self.assertEqual(api.folio_invoice(folio)["stay"]["virtual_card_due"], sold)
				row = self.listed(res.name)
				self.assertEqual((row["collector"], row["state"], row["amount"]), ("Virtual card", "in_house", sold))
				c = self.collection(res.name)
				self.assertEqual((c["collector"], c["state"], c["refund"]), ("Virtual card", "to_collect", 0.0))
				ctx = checkout.checkout_context(res.name)
				self.assertEqual(ctx["virtual_card"]["amount"], sold)
				self.assertEqual((sum(c["amount"] for c in ctx["collect"]), ctx["refunds"]), (sold, []))
				self.assertRegex(" ".join(n["message"] for n in ctx["notices"]), rf"Charge \D*{sold:,.2f} to the virtual card")
				# as the collect step does: the card's line, marked as the card's
				api.add_folio_payments([{"folio": c["folio"], "mode": ctx["virtual_card"]["mode"], "amount": c["amount"],
				                         "reference": "UT card", "idempotency_key": f"{cp.VIRTUAL_CARD_KEY}ut{early}:{c['folio']}"}
				                        for c in ctx["collect"]])
				ctx = checkout.checkout_context(res.name)
				back = added if early else 0.0
				self.assertEqual([(r["kind"], r["amount"], r["mode"]) for r in ctx["refunds"]],
				                 [("folio", back, "Card")] if early else [])
				self.assertEqual(ctx["collect"], [])
				for r in ctx["refunds"]:
					api.refund_folio_payment(folio, r["amount"], r["mode"], "UT back", payment_row=r.get("payment_row"))
				if early:  # the other leaves on its day: nothing to take nor to give back now
					api.check_out(res.name)
					self.settles_even(res.name)
				parts = cp.paid_by_the_guest(frappe.get_doc("Reservation", res.name), frappe.get_doc("Folio", folio).payments)
				self.assertEqual((round(sum(p.card for p in parts), 2), round(sum(p.amount for p in parts), 2)),
				                 (sold, added - back))

	def test_m17_a_virtual_card_charged_from_the_bill_is_asked_or_given_only_the_difference(self):  # HR-461g 2i
		# the card charged from the bill («Record payment» of Today opens it with the virtual card ticked: its
		# mark), by another amount than its part, or by its part before Booking cut the stay to one night:
		# check-out asks it, or gives back to it, only the difference; nothing is the guest's (I-1 of review 2i)
		rooms = (self.room, self.room2, make_room(PROP, self.rt, "382"))
		for (before, shorter, due, back), room in zip(((1900, False, 100.0, 0.0), (2100, False, 0.0, 100.0),
		                                               (2000, True, 0.0, 1000.0)), rooms):
			with self.subTest(before=before, shorter=shorter):
				res = self.book("ota", "credit_card", 0, nights=2, rate=1000)
				api.check_in(res.name, room=room)
				folio = guest_folio(res.name)
				# the bill offers to mark it: its stay names the channel whose virtual card pays
				self.assertEqual(api.folio_invoice(folio)["stay"]["virtual_card"],
				                 frappe.db.get_value("Reservation", res.name, "channel") or "OTA")
				with self.from_before():
					api.add_folio_payment(folio, "Card", before, reference="UT card before",
					                      idempotency_key=f"{cp.VIRTUAL_CARD_KEY}ut-before:{folio}")
				if shorter:
					self.modify(frappe.get_doc("Reservation", res.name), 1, 1000, collect="ota", ptype="credit_card")
				self.assertEqual(cp.card_due(res.name), due)
				ctx = checkout.checkout_context(res.name)
				self.assertEqual((ctx["virtual_card"] and ctx["virtual_card"]["amount"], [c["amount"] for c in ctx["collect"]]),
				                 (due or None, [due] if due else []))
				self.assertEqual([(r["kind"], r["amount"]) for r in ctx["refunds"]], [("virtual_card", back)] if back else [])
				if due:
					api.add_folio_payments([{"folio": folio, "mode": ctx["virtual_card"]["mode"], "amount": due,
					                         "reference": "UT card", "idempotency_key": f"{cp.VIRTUAL_CARD_KEY}ut:{folio}"}])
				for r in ctx["refunds"]:
					api.refund_folio_payment(folio, r["amount"], r["mode"], "UT back", payment_row=r.get("payment_row"))
				self.assertEqual(checkout.checkout_context(res.name)["refunds"], [])
				parts = cp.paid_by_the_guest(frappe.get_doc("Reservation", res.name), frappe.get_doc("Folio", folio).payments)
				self.assertEqual(round(sum(p.amount for p in parts if p.amount > 0), 2), 0.0)
				self.assertEqual(cp._card_charged(frappe.get_doc("Reservation", res.name)), 1000.0 if shorter else 2000.0)

	def test_m18d_the_virtual_card_is_only_charged_its_part_and_the_rest_is_asked_of_the_guest(self):  # HR-509c
		frappe.db.set_value("Property", PROP, "deposit_pct", 100)
		frappe.clear_document_cache("Property", PROP)

		def opens(res):  # how a payment opens: on the booking (and the check-in), on the bill
			state = deposit_state(frappe.get_doc("Reservation", res.name))
			stay = api.folio_invoice(guest_folio(res.name))["stay"]
			return (state["card_due"], state["guest_due"]), (stay["virtual_card_due"], stay["guest_due"])

		def card(res, amount):
			api.record_advance(res.name, amount, "Card", reference="UT HR509",
			                   idempotency_key=f"{cp.VIRTUAL_CARD_KEY}ut:{frappe.generate_hash(length=8)}")

		# 30 of tax by the guest's document, or an extra of theirs; `extra`: which of the two
		for extra, sold, brings, channel, room in ((False, 300, 300, "Booking.com", self.room), (True, 300, 300, "Booking.com", self.room2),
		                                           (False, 1000, 1000, "Despegar", make_room(PROP, self.rt, "382"))):
			with self.subTest(channel=channel, extra=extra):
				res = self.book("ota", "credit_card", 0, nights=1, rate=sold, channel=channel)
				folio, total = open_folio(res), float(res.amount_after_tax)
				if extra:
					api.add_folio_charge(folio, "Misc", "Airport transfer", 30)
				else:
					for row in res.night_rates:
						frappe.db.set_value("Reservation Night Rate", row.name, "gst_rate", 3000 / total)
					frappe.db.set_value("Reservation", res.name, {"amount_before_tax": total, "tax_amount": 30,
					                                              "amount_after_tax": total + 30})
				own = round(api.stay_due(res.name) - brings, 2)
				self.assertGreaterEqual(own, 30.0)
				self.assertEqual(opens(res), ((brings, own), (brings, own)))
				# all of it on the card: refused, and nothing is kept
				self.assertRaisesRegex(frappe.ValidationError, "to the virtual card, not to the guest", card, res, sold * 1.1 + own)
				self.assertRaisesRegex(frappe.ValidationError, "to the virtual card, not to the guest", self.charge_card, res,
				                       sold * 1.1 + own)
				self.assertEqual(frappe.db.count("Folio Payment", {"parent": folio}), 0)
				card(res, brings)
				self.assertEqual(opens(res), ((0.0, own), (0.0, own)))
				self.assertIsNone(api.folio_invoice(folio)["stay"]["virtual_card"])
				self.assertRaisesRegex(frappe.ValidationError, "nothing left to charge", card, res, own)
				# and check-out asks the guest for it
				api.check_in(res.name, room=room)
				self.assertEqual(api.folio_invoice(folio)["stay"]["guest_due"], own)
				ctx = checkout.checkout_context(res.name)
				self.assertEqual(([c["amount"] for c in ctx["collect"]], ctx["virtual_card"], ctx["refunds"]), ([own], None, []))

		# before the card's first day, only the guest's is asked; a booking its guest pays here is as it was
		res = self.book("ota", "credit_card", 5, nights=1, rate=300)
		api.add_folio_charge(open_folio(res), "Misc", "Airport transfer", 30)
		self.assertEqual(opens(res), ((0.0, 30.0), (0.0, 30.0)))
		self.assertEqual(api.folio_invoice(guest_folio(res.name))["stay"]["virtual_card"], "Booking.com")
		res = self.book("property", "credit_card", 5, nights=1, rate=300)
		self.assertNotIn("card_due", deposit_state(res))
		stay = api.folio_invoice(open_folio(res))["stay"]
		self.assertEqual((stay["virtual_card"], stay["virtual_card_due"], stay["guest_due"]), (None, 0.0, None))

	def test_m16_a_bill_that_cannot_be_worked_out_shows_no_figure(self):  # HR-461g
		# Today works out the bill of a guest in house with the nights still to come; when a row another
		# writer holds stops that, the posted figures miss those nights: 2000 paid on 3 nights of 1000 read as
		# 1000 or 2000 to give back, with the button beside it. No figure then, and nothing to give back
		from unittest.mock import patch
		res = self.book("property", "credit_card", 0, nights=3, rate=1000)
		api.check_in(res.name, room=self.room)
		api.add_folio_payment(guest_folio(res.name), "Card", 2000, reference="UT HR461g")
		self.assertEqual((self.listed(res.name)["state"], self.listed(res.name)["amount"]), ("in_house", 1000.0))
		held = frappe.QueryTimeoutError("Lock wait timeout exceeded; try restarting transaction")
		with patch("kamra.folio.post_remaining_nights", side_effect=held):
			listed, totals = self.listed(res.name), cp.to_collect(PROP)
			self.assertEqual((listed["state"], listed["amount"]), ("unknown", None))  # it stays on the list, and in no total
			self.assertEqual((totals["count"], totals["total"], totals["refunds"]["count"]), (0, 0.0, 0))
			self.assertIsNone(self.collection(res.name))
			row = next(r for r in api.front_desk_snapshot(PROP)["in_house"] if r["name"] == res.name)
			self.assertEqual((row["paid_total"], row["balance_due"]), (None, None))
		self.assertEqual(self.listed(res.name)["amount"], 1000.0)

	def test_g_a_stay_cut_short_after_it_was_paid_is_to_refund_at_once(self):  # HR-451
		res = self.book("property", "credit_card", 30, nights=3, penalty_in=25)
		api.record_advance(res.name, 1500, "Card", reference="UT HR451")
		self.modify(res, 2, 500, collect="property", ptype="credit_card")
		c = self.collection(res.name)
		self.assertEqual((c["state"], c["refund"], c["due"]), ("refund_due", 500.0, 0.0))
		row = self.listed(res.name)
		self.assertEqual((row["state"], row["amount"], row["status"]), ("refund", 500.0, "Confirmed"))
		api.refund_folio_payment(row["folio"], amount=500, mode="Card", reason="UT cut short")
		self.assertIsNone(self.listed(res.name))
		self.assertEqual(self.collection(res.name)["state"], "collected")

	def test_h_a_sale_that_waits_for_a_room_is_not_to_collect(self):  # HR-451
		for _ in range(2):
			self.book("property", "credit_card", 30)
		rev = {"event": "book", "booking_id": "H451", "ota_ref": "H451", "channel": "Booking.com",
			"room_type_external_id": "h380", "check_in": str(add_days(self.today, 30)), "currency": self.currency,
			"check_out": str(add_days(self.today, 32)), "adults": 2, "children": 0, "guest_name": "UT Espera",
			"total": 1000, "payment_collect": "property"}
		res = cm._apply_event(self.conn, rev, requested_reason=cm.OVERBOOKED)["reservation"]
		self.assertEqual(frappe.db.get_value("Reservation", res, "status"), "Requested")
		self.assertIsNone(self.listed(res))
		self.assertIsNone(self.collection(res))
		# and the card the guest signs does not say why it waited
		self.assertFalse(cm.printable_requests(frappe.get_doc("Reservation", res)))

	def test_f_a_cancel_in_time_is_refunded_from_the_folio(self):
		res = self.book("property", "credit_card", 30, penalty_in=25)
		api.record_advance(res.name, 1000, "Card", reference="UT HR380")
		before = self.vouchers()
		res = self.cancel(res)
		self.assertEqual((res.status, float(res.cancellation_fee)), ("Cancelled", 0.0))
		self.assertEqual(self.vouchers(), before)
		c = self.collection(res.name)
		self.assertEqual((c["state"], c["refund"]), ("refund_due", 1000.0))
		row = self.listed(res.name)
		self.assertEqual((row["state"], row["amount"]), ("refund", 1000.0))
		folio = guest_folio(res.name)
		self.assertEqual(row["folio"], folio)
		# the folio screen's Refund box: no payment_row, the till open
		api.refund_folio_payment(folio, amount=1000, mode="Card", reason="UT cancelled in time")
		self.assertAlmostEqual(float(frappe.db.get_value("Folio", folio, "balance")), 0)
		self.assertAlmostEqual(self.deposit_net(folio), 0)
		self.assertAlmostEqual(float(frappe.db.get_value("Reservation", res.name, "advance_paid")), 0)
		self.assertIsNone(self.listed(res.name))
		self.assertEqual(self.collection(res.name)["state"], "settled")

	# --- D-HR-169: a card payment without the virtual card's mark is asked whose it was ------

	def unmarked(self, res, amount, **kw):
		"""A payment by a card at the desk, the virtual card's box not ticked."""
		api.record_advance(res.name, amount, "Card", reference="UT HR537", **kw)

	def asked(self, name):
		return [a["amount"] for a in cp.card_asks(frappe.get_doc("Reservation", name))]

	def answer(self, name, card, only=None):
		for a in cp.card_asks(frappe.get_doc("Reservation", name))[:only]:
			cp.answer_card_payment(a["payment"], int(card))

	def answer_as_the_rule(self, name):
		"""Answer each payment asked about as the one rule of whose each payment is says (_cards_payments)."""
		res = frappe.get_doc("Reservation", name)
		cards = cp._cards_payments(res, cp._guest_payments(res))
		while asks := cp.card_asks(frappe.get_doc("Reservation", name)):
			cp.answer_card_payment(asks[0]["payment"], int(asks[0]["payment"] in cards))

	def card_bookings(self):
		"""Booking.com's virtual card, and Despegar's with and without its commission taken first."""
		for channel, first in (("Booking.com", 1), ("Despegar", 1), ("Despegar", 0)):
			self.agent(20, 16, first)
			self.later = getattr(self, "later", -3) + 3  # each on its own nights: two rooms only
			yield channel, first, self.net(channel=channel, arrive_in=self.later)

	def test_hr537_a_payment_of_just_the_card_says_whose_card_it_was(self):
		for card in (True, False):
			for channel, first, res in self.card_bookings():
				with self.subTest(card=card, channel=channel, first=first):
					due = cp.card_due(res.name)
					self.assertGreater(due, 0)
					if card:  # «Yes»: as the box ticked
						self.unmarked(res, due, idempotency_key=f"{cp.VIRTUAL_CARD_KEY}ut:{frappe.generate_hash(length=8)}")
					else:  # «No, it is the guest's card»
						self.unmarked(res, due, guest_card=1)
					c = self.collection(res.name)
					self.assertEqual((self.asked(res.name), c["ask"]), ([], []))
					if card:  # nothing is asked of the card again, on its page or on Today
						self.assertEqual(cp.card_due(res.name), 0.0)
						self.assertNotEqual((c["state"], c["collector"]), ("to_collect", "Virtual card"))
						self.assertNotEqual((self.listed(res.name) or {}).get("collector"), "Virtual card")
					else:  # the guest's: the virtual card is still to charge, all of it
						self.assertEqual(cp.card_due(res.name), due)
						self.assertEqual((c["state"], c["collector"], c["due"]), ("to_collect", "Virtual card", due))
						self.assertEqual((self.listed(res.name)["collector"], self.listed(res.name)["amount"]), ("Virtual card", due))

	def test_hr537_b_a_card_payment_taken_unmarked_is_asked_on_its_page(self):
		for card in (True, False):
			for channel, first, res in self.card_bookings():
				with self.subTest(card=card, channel=channel, first=first):
					due = cp.card_due(res.name)
					self.unmarked(res, due)
					api.record_advance(res.name, 40, "Cash", reference="UT HR537")
					# asked, on the page, Today and the no-show window, instead of the card again
					self.assertEqual(self.asked(res.name), [due])
					self.assertEqual([a["amount"] for a in self.collection(res.name)["ask"]], [due])
					self.assertEqual((self.listed(res.name)["state"], self.listed(res.name)["amount"]), ("ask", None))
					window = getdate(res.check_in_date) <= self.today  # the no-show window opens on its day
					if window:
						self.assertEqual(len(night_audit.no_show_preview(res.name)["ask"]), 1)
					self.answer(res.name, card)
					self.assertRaisesRegex(frappe.ValidationError, "already answered", self.answer_again, res)
					c, row = self.collection(res.name), self.listed(res.name)
					self.assertEqual((self.asked(res.name), c["ask"]), ([], []))
					if window:
						self.assertEqual(night_audit.no_show_preview(res.name)["ask"], [])
					if card:  # the card's: the 40 are the guest's, to give back, said alike on the page and Today
						self.assertEqual(cp.card_due(res.name), 0.0)
						self.assertEqual((c["state"], c["refund"], c["guest_refund"]), ("refund_due", 40.0, 40.0))
						self.assertEqual((row["state"], row["amount"]), ("refund", 40.0))
					else:  # the guest's own: the card is asked for all of its part, on the page and Today
						self.assertEqual(cp.card_due(res.name), due)
						self.assertEqual((c["state"], c["collector"], c["due"]), ("to_collect", "Virtual card", due))
						self.assertEqual((row["collector"], row["amount"]), ("Virtual card", due))

	def answer_again(self, res):
		pay = frappe.get_all("Folio Payment", filters={"parent": guest_folio(res.name), "mode": "Card"}, pluck="name")[0]
		cp.answer_card_payment(pay, 1)

	def test_hr537_c_a_card_charged_in_two_halves_is_asked_twice_and_charged_once(self):
		for channel, first, res in self.card_bookings():
			with self.subTest(channel=channel, first=first):
				due = cp.card_due(res.name)
				half = round(due / 2, 2)
				self.unmarked(res, half)
				self.unmarked(res, due - half)
				self.assertEqual(self.asked(res.name), [half, due - half])
				self.answer(res.name, True, only=1)
				self.assertEqual((self.asked(res.name), cp.card_due(res.name)), ([due - half], due - half))
				self.assertEqual(self.listed(res.name)["state"], "ask")  # one half marked: Today still asks the other
				self.answer(res.name, True)
				c = self.collection(res.name)
				self.assertEqual((self.asked(res.name), cp.card_due(res.name), c["ask"]), ([], 0.0, []))
				self.assertNotEqual((c["state"], c["collector"]), ("to_collect", "Virtual card"))
				self.assertIsNone(self.listed(res.name))  # nothing is asked twice

	def test_hr537_c2_one_half_the_card_and_the_other_the_guests_leaves_the_card_owing_on_today(self):
		for channel, first, res in self.card_bookings():
			with self.subTest(channel=channel, first=first):
				due = cp.card_due(res.name)
				half = round(due / 2, 2)
				self.unmarked(res, half)
				self.unmarked(res, due - half)
				self.answer(res.name, True, only=1)
				self.answer(res.name, False)
				# the card still owes the other half: the page and Today ask it, nothing is asked whose
				c, row = self.collection(res.name), self.listed(res.name)
				self.assertEqual((self.asked(res.name), cp.card_due(res.name), c["ask"]), ([], due - half, []))
				self.assertEqual((c["state"], c["collector"], c["due"]), ("to_collect", "Virtual card", due - half))
				self.assertEqual((row["collector"], row["amount"]), ("Virtual card", due - half))

	def test_hr537_g_an_open_question_stops_the_card_on_the_bill_the_room_and_check_out(self):
		# in house, the virtual card pays the 300 of the stay, and 300 were taken by a card at the desk unmarked:
		# whose they were is answered first, on the booking; till then nothing charges the card or gives them back
		from kamra import rooms
		res = self.book("ota", "credit_card", 0, nights=2, rate=150)
		api.check_in(res.name, room=self.room)
		folio = guest_folio(res.name)
		self.assertEqual((api.folio_invoice(folio)["stay"]["virtual_card_due"],
		                  rooms.room_detail(self.room)["stay"]["virtual_card_due"]), (300.0, 300.0))
		api.add_folio_payment(folio, "Card", 300, reference="UT HR537")
		self.assertEqual(self.asked(res.name), [300.0])
		ctx = checkout.checkout_context(res.name)
		self.assertEqual([b["message"] for b in ctx["blockers"] if b["code"] == "virtual_card_ask"],
		                 ["Answer first, on the booking, whose card the payment was."])
		self.assertEqual((ctx["virtual_card"], ctx["collect"], ctx["refunds"], ctx["actions"]["can_checkout"]),
		                 (None, [], [], False))
		self.assertEqual((api.folio_invoice(folio)["stay"]["virtual_card_due"],
		                  rooms.room_detail(self.room)["stay"]["virtual_card_due"]), (0.0, 0.0))
		self.assertRaisesRegex(frappe.ValidationError, "Answer first", api.add_folio_payment, folio, "Card", 300,
		                       reference="UT card", idempotency_key=f"{cp.VIRTUAL_CARD_KEY}ut-g:{folio}")
		self.answer(res.name, True)  # «Yes»: the card's; nothing is left to charge to it nor to give back
		ctx = checkout.checkout_context(res.name)
		self.assertEqual([b["code"] for b in ctx["blockers"] if b["code"] in ("virtual_card_ask", "owed", "refund")], [])
		self.assertEqual((ctx["virtual_card"], ctx["collect"], ctx["refunds"], ctx["settled"]), (None, [], [], True))

	def test_hr537_h_several_out_at_once_from_today_wait_for_the_answer(self):
		# two in house, each card paid at the desk; one with the box ticked, the other not: that one's bill is at
		# 0 too, but out it would leave Today and the card may never be charged. It stays, and says why.
		res, other = self.net(room=self.room), self.net(room=self.room2)
		self.charge_card(other, 200)
		api.add_folio_payment(guest_folio(res.name), "Card", 200, reference="UT HR537")
		self.assertEqual(self.asked(res.name), [200.0])
		out = {x["reservation"]: x for x in api.bulk_stays("check_out", [res.name, other.name])["results"]}
		self.assertEqual((out[other.name].get("done"), out[res.name].get("done")), (1, None))
		self.assertIn("Answer first, on the booking, whose card the payment was.", out[res.name]["error"])
		self.assertEqual([frappe.db.get_value("Reservation", r.name, "status") for r in (res, other)],
		                 ["Checked In", "Checked Out"])
		self.assertEqual(self.listed(res.name)["state"], "ask")
		self.answer(res.name, True)
		(row,) = api.bulk_stays("check_out", [res.name])["results"]
		self.assertEqual((row.get("done"), frappe.db.get_value("Reservation", res.name, "status")), (1, "Checked Out"))

	def test_hr537_i_cash_of_an_ended_stay_never_fills_todays_cap(self):
		# two that ended today: one cancelled free, its 40 in cash given back whole (nothing to ask, nothing owed),
		# and a no-show charged 250 by a card unmarked (asked). With room for one, Today lists the one asked:
		# the cash one, never asked, no longer holds the place for good, oldest first.
		cash = self.net(channel="Booking.com")
		api.record_advance(cash.name, 40, "Cash", reference="UT HR537")
		api.refund_folio_payment(guest_folio(cash.name), 40, "Cash", "Cancelled")
		frappe.db.set_value("Reservation", cash.name, "ota_free_cancel_until", add_days(self.today, 1))
		cash = self.cancel(cash)
		card = self.net(channel="Booking.com")
		self.unmarked(card, 250)
		card = self.ends(card, no_show=True)
		self.assertEqual((cash.status, self.asked(cash.name), self.asked(card.name)), ("Cancelled", [], [250.0]))
		self.assertIsNone(self.listed(cash.name))
		with patch.object(cp, "LIST_CAP", 1):
			self.assertEqual((self.listed(card.name) or {}).get("state"), "ask")

	def test_hr537_d_a_no_show_charged_over_on_the_card_says_the_same_everywhere_once_answered(self):
		# Booking.com, a resident: 2 nights of 125 with 10% on them; the card charged the whole stay
		res = self.net(channel="Booking.com")
		self.taxed(res, 2)
		self.unmarked(res, 250)
		res = self.ends(res, no_show=True)
		self.assertEqual(self.asked(res.name), [250.0])
		self.assertEqual((self.listed(res.name)["state"], len(self.collection(res.name)["ask"])), ("ask", 1))
		self.answer(res.name, True)
		# 125 back to the card, and the guest owes the 12.50 of tax: on the page, Today and the window
		c, money, row = self.collection(res.name), no_show_money(res.name), self.listed(res.name)
		self.assertEqual((c["state"], c["collector"], c["refund"], c["refund_parts"], c["due"]),
		                 ("refund_due", "Virtual card", 125.0, None, 12.5))
		self.assertEqual((money["card"], money["owes"], money["credit"]), (125.0, 12.5, 0.0))
		self.assertEqual((row["state"], row["collector"], row["amount"]), ("refund", "Virtual card", 125.0))

	def test_hr537_e_no_question_without_a_virtual_card(self):
		direct = make_reservation(PROP, self.rt, str(self.today), str(add_days(self.today, 2)))
		self.unmarked(direct, 100)
		for first in (1, 0):  # Despegar paid at the hotel, its commission taken first or not
			self.agent(20, 16, first)
			res = self.at_hotel(nights=2, arrive_in=3 + 3 * first)
			self.unmarked(res, 420)
			with self.subTest(first=first):
				self.assertEqual((self.asked(res.name), self.collection(res.name)["ask"]), ([], []))
		self.assertEqual(self.asked(direct.name), [])
		self.assertRaisesRegex(frappe.ValidationError, "already answered", self.answer_again, direct)

	def test_hr537_f_despegar_no_show_charged_over_says_the_same_everywhere_once_answered(self):
		# Despegar's card brings 200 of the 250 sold; charged it all twice over, unmarked
		for first in (1, 0):
			with self.subTest(first=first):
				self.agent(20, 16, first)
				res = self.net(channel="Despegar", arrive_in=0)
				self.taxed(res, 2)
				self.unmarked(res, 400)
				res = self.ends(res, no_show=True)
				self.assertEqual((self.asked(res.name), self.listed(res.name)["state"]), ([400.0], "ask"))
				self.answer(res.name, True)
				c, money, row = self.collection(res.name), no_show_money(res.name), self.listed(res.name)
				card = (c["refund_parts"] or {}).get("card", c["refund"])
				self.assertEqual((c["state"], c["collector"]), ("refund_due", "Virtual card"))
				self.assertEqual((card, max(0.0, c["due"])), (300.0, 12.5))
				self.assertEqual((card, max(0.0, c["due"])), (money["card"], money["owes"]))
				self.assertEqual((row["state"], (row["parts"] or {}).get("card", row["amount"])), ("refund", card))
				res.db_set("status", "Cancelled", update_modified=False)  # out of the way of the next one's room

	# --- L59-1: «No, it was the guest's card» leaves the virtual card to charge whole, and the guest's back ------

	def screens(self, res):
		"""What the page, Today and the bill say of a stay the virtual card pays: (state, who, due, to the guest
		after the card) of the page, (who, amount) of Today's row, and what the bill proposes to charge the card."""
		c, row = self.collection(res.name), self.listed(res.name) or {}
		return ((c["state"], c["collector"], c["due"], c["guest_refund"]), (row.get("collector"), row.get("amount")),
		        api.folio_invoice(guest_folio(res.name))["stay"]["virtual_card_due"])

	def guests_own(self, channel, ended):
		"""A stay of `channel` that the guest paid whole by their own card at the desk, unmarked, answered «No»
		once it `ended` (a no-show, a late cancel) or while it is still to come (None): (it, what they paid)."""
		res = self.net(channel=channel, arrive_in=0 if ended != "cancel" else 30)
		paid = cp.card_due(res.name)
		self.unmarked(res, paid)
		if ended:
			res = self.ends(res, no_show=ended == "no_show")
		self.assertEqual(self.asked(res.name), [paid])
		self.answer(res.name, False)
		return frappe.get_doc("Reservation", res.name), paid

	def then_the_card(self, res, card, paid):
		"""The card charged what it was asked: the guest is given back all they paid, on the page and Today."""
		self.charge_card(res, card)
		c, row = self.collection(res.name), self.listed(res.name)
		self.assertEqual((c["state"], c["refund"], c["guest_refund"]), ("refund_due", paid, paid))
		self.assertEqual((row["state"], row["amount"], (row["parts"] or {}).get("guest", row["amount"])), ("refund", paid, paid))
		self.assertEqual(cp.card_due(res.name), 0.0)

	def each_card(self):
		for channel, first in (("Booking.com", 1), ("Despegar", 1), ("Despegar", 0)):
			self.agent(20, 16, first)
			yield channel, first

	def test_l59_1_a_no_show_paid_by_the_guests_own_card_leaves_the_card_whole_and_gives_theirs_back(self):
		for channel, first in self.each_card():
			with self.subTest(channel=channel, first=first):
				res, paid = self.guests_own(channel, "no_show")
				card = cp.card_due(res.name)
				self.assertGreater(card, 0)
				self.assertEqual(self.screens(res), (("to_collect", "Virtual card", card, paid), ("Virtual card", card), card))
				self.then_the_card(res, card, paid)
				res.db_set("status", "Cancelled", update_modified=False)  # out of the way of the next one's room

	def test_l59_1_b_a_late_cancel_paid_by_the_guests_own_card_leaves_the_card_whole_and_gives_theirs_back(self):
		for fee in ("First Night", "Full Stay"):
			frappe.db.set_value("Property", PROP, "cancellation_fee", fee)  # with the whole stay, its bill owes 0
			for channel, first in self.each_card():
				with self.subTest(channel=channel, first=first, fee=fee):
					res, paid = self.guests_own(channel, "cancel")
					card = cp.card_due(res.name)
					self.assertGreater(card, 0)
					self.assertEqual(self.screens(res), (("to_collect", "Virtual card", card, paid), ("Virtual card", card), card))
					self.assertEqual(self.letter(res), (paid, paid))
					self.then_the_card(res, card, paid)
					self.assertEqual(self.letter(res), (paid, paid))

	def test_l59_1_c_the_no_show_window_of_one_paid_by_the_guests_own_card_says_what_comes_after(self):
		frappe.db.set_value("Property", PROP, "no_show_charge", "Full Stay")
		for channel, first in self.each_card():
			with self.subTest(channel=channel, first=first):
				res, paid = self.guests_own(channel, None)
				card = cp.card_due(res.name)
				self.assertEqual(self.screens(res), (("to_collect", "Virtual card", card, paid), ("Virtual card", card), card))
				pre = night_audit.no_show_preview(res.name)
				# once marked, the card is asked its part of the fee, and what the guest paid goes back after it
				res = self.ends(res, no_show=True)
				after = cp.card_due(res.name)
				self.assertEqual(after, card)  # the fee is the whole stay: the card pays the same after
				self.assertEqual((pre["ask"], pre["card_due_after"], pre["credit_after"], pre["card_after"], pre["owes_after"]),
				                 ([], after, paid, 0.0, 0.0))
				self.assertEqual(self.screens(res), (("to_collect", "Virtual card", after, paid), ("Virtual card", after), after))
				self.then_the_card(res, after, paid)
				res.db_set("status", "Cancelled", update_modified=False)

	# --- L60: what the guest paid at the hotel with money of their own (cash, a transfer, a payment link), never
	# asked whose it was, leaves the virtual card of a stay that ended to charge whole too, and theirs back after ---

	OWN_MONEY = ("Cash", "Bank Transfer", "link")

	def own_money(self, res, mode, amount):
		"""The guest pays `amount` at the hotel with money of their own: cash, a transfer or a payment link
		(which the gateway may say was paid by card: it is the guest's all the same)."""
		if mode == "link":
			ref = frappe.generate_hash(length=8)
			payments.settle_payment_link(guest_folio(res.name) or open_folio(res), "link-ut-" + ref, amount, mode="Card",
			                             reference="pay-ut-" + ref)
		else:
			api.record_advance(res.name, amount, mode, reference="UT HR539")

	def guests_money(self, channel, ended, mode):
		"""A stay of `channel` that the guest paid whole with money of their own, nothing asked, once it `ended`
		(a no-show, a late cancel) or while it is still to come (None): (it, what they paid)."""
		for name in getattr(self, "l60_stays", []):  # out of the way of the next one's room, red or green
			frappe.db.set_value("Reservation", name, "status", "Cancelled", update_modified=False)
		res = self.net(channel=channel, arrive_in=0 if ended != "cancel" else 30)
		self.l60_stays = [*getattr(self, "l60_stays", []), res.name]
		paid = cp.card_due(res.name)
		self.own_money(res, mode, paid)
		if ended:
			res = self.ends(res, no_show=ended == "no_show")
		self.assertEqual(self.asked(res.name), [])
		return frappe.get_doc("Reservation", res.name), paid

	def each_card_and_money(self):
		for channel, first in self.each_card():
			for mode in self.OWN_MONEY:
				yield channel, first, mode

	def test_l60_a_no_show_paid_with_the_guests_own_money_leaves_the_card_whole_and_gives_theirs_back(self):
		for channel, first, mode in self.each_card_and_money():
			with self.subTest(channel=channel, first=first, mode=mode):
				res, paid = self.guests_money(channel, "no_show", mode)
				card = cp.card_due(res.name)
				self.assertGreater(card, 0)
				self.assertEqual(self.screens(res), (("to_collect", "Virtual card", card, paid), ("Virtual card", card), card))
				self.then_the_card(res, card, paid)
				res.db_set("status", "Cancelled", update_modified=False)  # out of the way of the next one's room

	def test_l60_b_a_late_cancel_paid_with_the_guests_own_money_leaves_the_card_whole_and_gives_theirs_back(self):
		for fee in ("First Night", "Full Stay"):
			frappe.db.set_value("Property", PROP, "cancellation_fee", fee)  # with the whole stay, its bill owes 0
			for channel, first, mode in self.each_card_and_money():
				with self.subTest(channel=channel, first=first, mode=mode, fee=fee):
					res, paid = self.guests_money(channel, "cancel", mode)
					card = cp.card_due(res.name)
					self.assertGreater(card, 0)
					self.assertEqual(self.screens(res), (("to_collect", "Virtual card", card, paid), ("Virtual card", card), card))
					self.assertEqual(self.letter(res), (paid, paid))
					self.then_the_card(res, card, paid)
					self.assertEqual(self.letter(res), (paid, paid))

	def test_l60_c_the_no_show_window_of_one_paid_with_the_guests_own_money_says_what_comes_after(self):
		for charge in ("First Night", "Full Stay"):
			frappe.db.set_value("Property", PROP, "no_show_charge", charge)
			for channel, first, mode in self.each_card_and_money():
				with self.subTest(channel=channel, first=first, mode=mode, charge=charge):
					res, paid = self.guests_money(channel, None, mode)
					card = cp.card_due(res.name)
					# still to come, as before: the card first, whole; the guest's money goes back at check-out
					self.assertEqual(self.screens(res), (("to_collect", "Virtual card", card, 0.0), ("Virtual card", card), card))
					pre = night_audit.no_show_preview(res.name)
					# once marked, the card is asked its part of the fee, and what the guest paid goes back after it
					res = self.ends(res, no_show=True)
					after = cp.card_due(res.name)
					self.assertGreater(after, 0)
					self.assertEqual((pre["ask"], pre["card_due_after"], pre["credit_after"], pre["card_after"], pre["owes_after"]),
					                 ([], after, paid, 0.0, 0.0))
					self.assertEqual(self.screens(res), (("to_collect", "Virtual card", after, paid), ("Virtual card", after), after))
					self.then_the_card(res, after, paid)
					res.db_set("status", "Cancelled", update_modified=False)

	def test_l60_d_a_card_charged_in_parts_follows_what_is_left_and_nothing_goes_back_before_it_or_twice(self):
		for channel, first in self.each_card():
			with self.subTest(channel=channel, first=first):
				res, paid = self.guests_money(channel, "no_show", "Cash")
				card = cp.card_due(res.name)
				# before the card is charged, the bill gives back no more than what is over the fee
				folio = guest_folio(res.name)
				over = -float(frappe.db.get_value("Folio", folio, "balance"))
				self.assertLess(over, paid)
				with self.assertRaises(frappe.ValidationError):
					api.refund_folio_payment(folio, paid, "Cash", "UT HR539")
				api.refund_folio_payment(folio, over, "Cash", "UT HR539")
				kept = round(paid - over, 2)
				self.assertEqual(self.screens(res), (("to_collect", "Virtual card", card, kept), ("Virtual card", card), card))
				# a part of the card: the rest of it is asked, and the guest is still told all that is theirs
				self.charge_card(res, 60)
				left = round(card - 60, 2)
				self.assertEqual(cp.card_due(res.name), left)
				self.assertEqual(self.screens(res), (("to_collect", "Virtual card", left, kept), ("Virtual card", left), left))
				self.then_the_card(res, left, kept)
				res.db_set("status", "Cancelled", update_modified=False)

	def test_l60_e_without_a_virtual_card_or_before_it_ends_nothing_changes(self):
		# the hotel collects: a no-show paid in cash gives back what is over the fee, no card anywhere
		res = self.book("property", "credit_card", 0)
		api.record_advance(res.name, 1000, "Cash", reference="UT HR539")
		res = self.ends(res, no_show=True)
		c, over = self.collection(res.name), -float(frappe.db.get_value("Folio", guest_folio(res.name), "balance"))
		self.assertFalse(cp.card_first(res))
		self.assertGreater(over, 0)
		self.assertEqual((c["state"], c["collector"], c["refund"], c["guest_refund"]), ("refund_due", "Hotel", over, over))
		res.db_set("status", "Cancelled", update_modified=False)
		# the platform's virtual card, still to come, paid in cash: the card first, whole, as before
		res, paid = self.guests_money("Booking.com", None, "Cash")
		self.assertFalse(cp.card_first(res))
		self.assertEqual(self.screens(res), (("to_collect", "Virtual card", 250.0, 0.0), ("Virtual card", 250.0), 250.0))

	def test_l60_f_the_no_show_window_with_part_of_the_card_charged_says_what_the_page_says_after(self):
		# a part of the card charged before, the rest paid in cash: once marked, the card is asked the rest of its
		# part of the fee, and all the guest paid goes back after it, on the window as on the page, Today and the bill
		for charge in ("First Night", "Full Stay"):
			frappe.db.set_value("Property", PROP, "no_show_charge", charge)
			for channel, first in self.each_card():
				with self.subTest(channel=channel, first=first, charge=charge):
					for name in getattr(self, "l60_stays", []):  # out of the way of the next one's room
						frappe.db.set_value("Reservation", name, "status", "Cancelled", update_modified=False)
					res = self.net(channel=channel)
					self.l60_stays = [*getattr(self, "l60_stays", []), res.name]
					self.charge_advance(res, 48)
					paid = round(cp.card_due(res.name), 2)
					api.record_advance(res.name, paid, "Cash", reference="UT HR539")
					pre = night_audit.no_show_preview(res.name)
					res = self.ends(res, no_show=True)
					after = cp.card_due(res.name)
					self.assertGreater(after, 0)
					self.assertEqual((pre["ask"], pre["card_due_after"], pre["credit_after"], pre["card_after"], pre["owes_after"]),
					                 ([], after, paid, 0.0, 0.0))
					self.assertEqual(self.screens(res), (("to_collect", "Virtual card", after, paid), ("Virtual card", after), after))
					self.then_the_card(res, after, paid)

	def test_l60_g_cash_kept_as_a_forfeited_deposit_never_fills_todays_cap(self):
		# a no-show whose card was charged its part and whose cash the desk kept as a forfeited deposit owes
		# nobody anything: it does not hold Today's place for good, oldest first, against one that owes
		kept = self.net(channel="Booking.com")
		self.charge_advance(kept, 125)
		api.record_advance(kept.name, 40, "Cash", reference="UT HR539")
		night_audit.eod_mark_no_show(kept.name)
		night_audit.settle_no_show_credit(kept.name, "Keep as forfeited deposit", "UT", mode="Cash")
		kept = frappe.get_doc("Reservation", kept.name)
		self.assertEqual((float(frappe.db.get_value("Folio", guest_folio(kept.name), "balance")), cp.card_first(kept)), (0.0, False))
		self.assertIsNone(self.listed(kept.name))
		# Despegar puts its commission on the folio as an OTA Prepaid line once the card is charged (ota-collect:,
		# never given back): with the guest's cash given back, the stay owes nobody anything either (HR-539c)
		gone, paid = self.guests_money("Despegar", "no_show", "Cash")
		self.then_the_card(gone, cp.card_due(gone.name), paid)
		self.assertGreater(self.fees(gone), 0)
		api.refund_folio_payment(guest_folio(gone.name), paid, "Cash", "UT HR539c")
		gone = frappe.get_doc("Reservation", gone.name)
		self.assertEqual((float(frappe.db.get_value("Folio", guest_folio(gone.name), "balance")), cp.card_first(gone)), (0.0, False))
		self.assertIsNone(self.listed(gone.name))
		# nor a payment link the gateway said was by card (its key, gateway:), kept as the forfeited deposit as the
		# cash above; nor a card payment at the desk given back whole, a mistake set right: neither is asked whose
		# card it was (HR-546)
		link = self.net(channel="Booking.com")
		self.l60_stays = [*self.l60_stays, link.name]
		self.charge_advance(link, 125)
		self.own_money(link, "link", 40)
		night_audit.eod_mark_no_show(link.name)
		night_audit.settle_no_show_credit(link.name, "Keep as forfeited deposit", "UT", mode="Cash")
		mistake = self.net(channel="Booking.com")
		self.l60_stays = [*self.l60_stays, mistake.name]
		self.charge_advance(mistake, 125)
		api.record_advance(mistake.name, 30, "Card", reference="UT HR546")
		row = next(p.name for p in frappe.get_doc("Folio", guest_folio(mistake.name)).payments if p.reference == "UT HR546")
		api.refund_folio_payment(guest_folio(mistake.name), 30, "Card", "UT HR546", payment_row=row)
		night_audit.eod_mark_no_show(mistake.name)
		# nor the tax the guest paid in cash once what was over on the card went back to it (HR-517, n21); nor a
		# card of the guest's own for what the desk typed, the platform's card charged its part already (case 3):
		# settled, they leave Today's cap to the ones that owe, however many of them come first (HR-546)
		taxed = self.net(channel="Booking.com")
		self.l60_stays = [*self.l60_stays, taxed.name]
		self.taxed(taxed, 2)
		self.charge_advance(taxed, 137.5)
		taxed = self.ends(taxed, no_show=True)
		self.give_back(taxed, 12.5)
		api.add_folio_payment(guest_folio(taxed.name), "Cash", 12.5)
		# (the whole stay for not coming: the card pays what the platform sold, all charged, and no more)
		was = frappe.db.get_value("Property", PROP, "no_show_charge")
		frappe.db.set_value("Property", PROP, "no_show_charge", "Full Stay")
		frappe.clear_document_cache("Property", PROP)
		typed = self.net(channel="Booking.com")
		self.l60_stays = [*self.l60_stays, typed.name]
		self.charge_advance(typed, 250)
		api.add_folio_charge(guest_folio(typed.name), "Misc", "Minibar", 20)
		extra = frappe.get_doc("Folio", guest_folio(typed.name)).charges[-1].total
		api.add_folio_payment(guest_folio(typed.name), "Card", extra)
		typed = self.ends(typed, no_show=True)
		frappe.db.set_value("Property", PROP, "no_show_charge", was)
		frappe.clear_document_cache("Property", PROP)
		for x in (link, mistake, taxed, typed):
			x = frappe.get_doc("Reservation", x.name)
			self.assertEqual((float(frappe.db.get_value("Folio", guest_folio(x.name), "balance")), cp.card_first(x),
			                  cp.card_asks(x)), (0.0, False, []))
			self.assertIsNone(self.listed(x.name))
		owes, paid = self.guests_money("Booking.com", "no_show", "Cash")
		with patch.object(cp, "LIST_CAP", 1):
			self.assertEqual((self.listed(owes.name) or {}).get("amount"), cp.card_due(owes.name))

	def test_l60_h_the_window_once_marked_says_what_goes_back_now_and_after_the_card_as_the_page(self):
		# once marked, the step to refund or keep gives what is over the fee now, and apart what goes back to the
		# guest once the card is charged: together, what the page says goes back (HR-539b)
		from kamra import night_audit
		frappe.db.set_value("Property", PROP, "no_show_charge", "First Night")
		frappe.clear_document_cache("Property", PROP)

		def now_and_after(res, out):
			res = frappe.get_doc("Reservation", res.name)
			told = self.collection(res.name)["guest_refund"]
			self.assertEqual(round(out["credit"] + out.get("guest_after", 0.0), 2), told)
			return res, told

		# Despegar, 48 on the card and 60 in cash (HR-539): 8 now, 52 after, 60 on the page
		res = self.net()
		self.l60_stays = [*getattr(self, "l60_stays", []), res.name]
		self.charge_advance(res, 48)
		api.record_advance(res.name, 60, "Cash", reference="UT HR539b")
		out = night_audit.eod_mark_no_show(res.name)
		self.assertEqual((out["card"], out["credit"], out.get("guest_after"), out["owes"]), (0.0, 8.0, 52.0, 0.0))
		res, told = now_and_after(res, out)
		self.assertEqual(told, 60.0)
		# either way, the card is asked 52 and the 52 go back after it: the 8 kept are the guest's own money,
		# never the card's (they asked the card 58.40 and gave back 58.40, the commission at 26.60)
		for action in ("Keep as forfeited deposit", "Refund"):
			with self.subTest(action=action):
				frappe.db.savepoint("ut_l60_h")
				night_audit.settle_no_show_credit(res.name, action, "UT", mode="Cash")
				self.assertEqual(self.screens(res), (("to_collect", "Virtual card", 52.0, 52.0), ("Virtual card", 52.0), 52.0))
				self.then_the_card(res, 52.0, 52.0)
				self.assertEqual(self.fees(res), 25.0)
				frappe.db.rollback(save_point="ut_l60_h")
		res.db_set("status", "Cancelled", update_modified=False)
		# «No, it was the guest's card» (L59-1) and cash, each card: the fee of one night of two paid whole
		for channel, first in self.each_card():
			for how in ("own card", "Cash"):
				with self.subTest(channel=channel, first=first, how=how):
					if how == "Cash":
						res, paid = self.guests_money(channel, None, how)
					else:
						res, paid = self.guests_own(channel, None)
					out = night_audit.eod_mark_no_show(res.name)
					res, told = now_and_after(res, out)
					self.assertEqual(told, paid)
					self.assertGreater(out["credit"], 0)
					self.assertGreater(out.get("guest_after", 0.0), 0)
					self.assertEqual(out["card"], 0.0)
					res.db_set("status", "Cancelled", update_modified=False)

	def test_l60_i_todays_list_works_out_the_guests_money_in_one_pass_not_per_payment(self):
		# L60-1: what went back of each payment and what the desk typed on each stay's bills are summed once
		# for the whole list; a subquery run again for every payment of every stay made «Hoy» take seconds
		# with a year of bills (dev, 1.201 stays: 7,5 s for the query alone)
		res, paid = self.guests_money("Booking.com", "no_show", "Cash")
		sql, seen = frappe.local.db.sql, []

		def spy(query, *args, **kwargs):
			if "FROM `tabReservation` r" in str(query) and "own.reservation" in str(query):  # the candidates (HR-546: no LIMIT)
				seen.append((query, args, kwargs))
			return sql(query, *args, **kwargs)

		with patch.object(frappe.local.db, "sql", spy):
			self.assertEqual((self.listed(res.name) or {}).get("amount"), cp.card_due(res.name))
		self.assertEqual(len(seen), 1)
		query, args, kwargs = seen[0]
		plan = sql("EXPLAIN " + query, *args, **{**kwargs, "as_dict": True})
		# only the voucher of a cancel (dv) is looked up per stay, as before L60; a void of a line (NOT_VOIDED's
		# v), only through its own index (HR-541), never by reading every line again
		self.assertEqual([p["table"] for p in plan if p["select_type"] == "DEPENDENT SUBQUERY" and p["table"] != "dv"
		                  and not (p["table"] == "v" and p["key"])], [])

	def test_hr541_todays_list_reads_each_stays_money_once_not_again_per_stay(self):
		# HR-541: «Hoy» read each stay's booking, payments and bills again in every helper it asked (dev, 1.201
		# stays: ~1.951 queries a load, 3 s; 3.240 stays: 23.000, 11 s): they are read once for the whole list,
		# so twice the stays cost no more queries. Of each: a card to charge, one the guest paid with their own
		# cash, one paid by a card at the desk and asked whose it was, one cancelled with the cash to give back.
		# And (67I) Booking.com sales keyed in at the desk with an extra guest, whose history says what the platform
		# sold: as they came, which ask nothing of it, and a night longer, whose history is read once for the list
		# (Version, Channel Booking Revision): a query of each for all of them, not 2 for each in every helper (the
		# first stays have them; what else they read is theirs, and the same on both lists).
		sql, seen, keys = frappe.local.db.sql, [], set()
		frappe.db.set_value("Property", PROP, "whole_price_follows_dates", 1)
		frappe.db.set_value("Room Type", self.rt, "max_extra_beds", 1)
		frappe.clear_document_cache("Property", PROP)
		frappe.clear_document_cache("Room Type", self.rt)
		for room in ("382", "383", "384"):  # the keyed ones stay on the nights the others fill
			make_room(PROP, self.rt, room)

		def spy(query, *args, **kwargs):
			seen.append(query)
			return sql(query, *args, **kwargs)

		def keyed(arrive, longer):
			ci = add_days(self.today, arrive)
			name = api.create_booking(PROP, self.rt, str(ci), str(add_days(ci, 3)), "UT HR541 keyed",
			                          booked_via="Booking.com", ota_ref="UT541-" + frappe.generate_hash(length=8),
			                          ota_total=3000, over_capacity_guests=1, over_capacity_charge=100,
			                          over_capacity_reason="UT")["reservation"]
			frappe.db.set_value("Reservation", name, {"ota_collect": cp.VIRTUAL_CARD, "is_pay_at_hotel": 0})
			if longer:  # a night more, kept in its history as the site keeps it (tests keep none by default)
				res = frappe.get_doc("Reservation", name)
				res.check_out_date = add_days(ci, 4)
				res.save(ignore_permissions=True, ignore_version=False)
			keys.add(name)
			return name

		def history():  # the queries of `seen` that read a booking's history
			return sum("tabVersion" in str(q) or "Channel Booking Revision" in str(q) for q in seen)

		def on_top(name):
			"""What the total of a keyed sale holds on top of the nights the platform sold, and how many queries
			read its history to know which ones it sold."""
			res = frappe.get_doc("Reservation", name)
			seen.clear()
			with patch.object(frappe.local.db, "sql", spy):
				got = res.on_top_of_hotel_nights()
			return got, history()

		def stays(first, with_keyed=False):
			out = []
			for i in range(3):
				if with_keyed:
					out += [keyed(first + 6 * i + 1, False), keyed(first + 6 * i + 2, True)]
				arrive = first + 6 * i
				out.append(self.net(arrive_in=arrive).name)
				res = self.net(arrive_in=arrive)
				self.own_money(res, "Cash", cp.card_due(res.name))
				out.append(res.name)
				res = self.net(arrive_in=arrive + 3)
				self.unmarked(res, cp.card_due(res.name))
				out.append(res.name)
				res = self.net(arrive_in=arrive + 3)
				self.own_money(res, "Cash", 60)
				out.append(self.cancel(res).name)
			return out

		def listed():
			seen.clear()
			with patch.object(frappe.local.db, "sql", spy):
				rows = cp.to_collect(PROP)["rows"]
			self.assertEqual(history(), 2)  # one Version and one Channel Booking Revision, for every stay
			return {r["name"]: r["state"] for r in rows}, len(seen)

		first = stays(10, with_keyed=True)
		listed()  # what is read once a process (the meta of each doctype) is not the list's
		some, queries = listed()
		self.assertEqual({some[n] for n in first if n not in keys}, {"upcoming", "ask", "refund"})
		self.assertEqual({some[n] for n in first if n in keys}, {"now"})  # their card is charged now
		# a total that holds no more than the nights the platform sold does not read the history; one with the
		# extra guest of a night it did not sell does (and its card does not pay it)
		self.assertEqual([on_top(first[i]) for i in (0, 6, 12)], [(0.0, 0)] * 3)
		self.assertEqual({on_top(first[i])[0] > 0 for i in (1, 7, 13)}, {True})
		more = stays(40)
		every, again = listed()
		self.assertEqual({every[n] for n in more}, {"upcoming", "ask", "refund"})
		self.assertEqual(len(every), len(some) + len(more))
		self.assertEqual(again, queries)

	# --- HR-557 (D-HR-171): «La tarjeta no pasó». The desk says the virtual card of a stay that ended did not go
	# through: it leaves Today, and takes no place in its cap; its page says what the card owes is to be claimed from the
	# platform. Nothing is charged to the guest, nor given back to them for it (D-HR-170: after the card) ---

	def money_of_the_guest(self, res):
		"""Everything the guest's bill has of the stay's money: its payments and charges, and what it owes."""
		folio = frappe.get_doc("Folio", guest_folio(res.name))
		return (sorted((p.name, float(p.amount), p.mode) for p in folio.payments),
		        sorted((c.name, float(c.total)) for c in folio.charges), float(folio.balance))

	def test_hr557_a_the_card_that_did_not_go_through_leaves_today_and_is_to_claim_of_the_platform(self):
		for channel, first in self.each_card():
			for ended in ("no_show", "cancel"):
				with self.subTest(channel=channel, first=first, ended=ended):
					res, paid = self.guests_money(channel, ended, "Cash")
					card = cp.card_due(res.name)
					self.assertGreater(card, 0)
					self.assertEqual(self.screens(res), (("to_collect", "Virtual card", card, paid), ("Virtual card", card), card))
					self.assertIsNone(self.collection(res.name)["card_declined"])
					before = self.money_of_the_guest(res)
					got = cp.mark_card_declined(res.name)
					self.assertEqual(got["card_declined"]["by"], frappe.utils.get_fullname("Administrator"))
					self.assertEqual(frappe.db.get_value("Reservation", res.name, cp.CARD_DECLINED_BY), "Administrator")
					self.assertTrue(frappe.db.get_value("Reservation", res.name, cp.CARD_DECLINED_ON))
					# out of Today; the page: to be claimed from the platform, the card's whole part, theirs back after it
					self.assertIsNone(self.listed(res.name))
					c = self.collection(res.name)
					self.assertEqual((c["state"], c["collector"], c["due"], c["guest_refund"]), ("to_collect", "Virtual card", card, paid))
					self.assertEqual(c["card_declined"], got["card_declined"])
					# nothing charged to the guest, nothing given back to them, the card still owes its part
					self.assertEqual(self.money_of_the_guest(res), before)
					self.assertEqual(cp.card_due(res.name), card)
					# said again, nothing changes; said by mistake, it is back on Today as it was
					self.assertEqual(cp.mark_card_declined(res.name)["card_declined"], got["card_declined"])
					self.assertIsNone(cp.mark_card_declined(res.name, 0)["card_declined"])
					self.assertEqual(self.screens(res), (("to_collect", "Virtual card", card, paid), ("Virtual card", card), card))
					self.assertIsNone(frappe.db.get_value("Reservation", res.name, cp.CARD_DECLINED_BY))
					self.assertEqual(self.money_of_the_guest(res), before)
					res.db_set("status", "Cancelled", update_modified=False)

	def test_hr557e_in_house_whose_card_does_not_go_through_leaves_with_it_to_be_claimed(self):
		"""HR-557b (D-HR-171): una alojada cuya tarjeta virtual no pasa no podía salir («is still owed») ni marcarse, y se
		quedaba «por cobrar» en «Hoy» para siempre. Marcada, sale de «Hoy»; la salida no la cobra ni se la pide al
		huésped, que paga solo lo suyo; fuera, la ficha la dice a reclamar; si pasa después, se cobra como siempre."""
		from kamra.folio import post_remaining_nights

		res = self.net(channel="Booking.com", room=self.room)
		card = cp.card_due(res.name)
		self.assertGreater(card, 0)
		self.assertIsNotNone(self.listed(res.name))
		got = cp.mark_card_declined(res.name)
		self.assertTrue(got["card_declined"])
		self.assertIsNone(self.listed(res.name))
		post_remaining_nights(res)
		ctx = checkout.checkout_context(res.name)
		self.assertIsNone(ctx["virtual_card"])
		self.assertIn("virtual_card_declined", [n["code"] for n in ctx["notices"]])
		own = round(float(frappe.db.get_value("Folio", guest_folio(res.name), "balance")) - card, 2)
		self.assertEqual(round(sum(c["amount"] for c in ctx["collect"]), 2), max(own, 0.0))
		if own > 0:
			api.add_folio_payment(guest_folio(res.name), "Cash", own, reference="UT HR557b")
		api.check_out(res.name)
		res = frappe.get_doc("Reservation", res.name)
		self.assertEqual(res.status, "Checked Out")
		c = self.collection(res.name)
		self.assertEqual((c["state"], c["collector"], c["due"]), ("to_collect", "Virtual card", card))
		self.assertTrue(c["card_declined"])
		# gone, the mark is not taken back: its page would keep the card's part with nothing saying to claim it
		with self.assertRaises(frappe.ValidationError):
			cp.mark_card_declined(res.name, 0)
		self.assertTrue(self.collection(res.name)["card_declined"])
		self.charge_card(res, card)  # it went through after all: charged as ever, the mark says nothing more
		c = self.collection(res.name)
		self.assertNotEqual(c["state"], "to_collect")
		self.assertIsNone(c["card_declined"])

	def test_hr557c_in_house_marked_claims_only_the_card_and_says_the_guests_own_part_apart(self):
		"""HR-557c (INV-275): una alojada de Booking con tarjeta virtual de 250, el IVA del documento (+25) y un extra,
		marcada «La tarjeta no pasó»: la ficha ponía «A reclamar a Booking.com» la cuenta entera (296). Reclama lo de la
		tarjeta, la cifra de «Hoy», del registro y de la salida, y dice aparte lo del huésped: lo que la salida le cobra."""
		from kamra.folio import post_remaining_nights

		res = self.net(channel="Booking.com", room=self.room)
		self.taxed(res, 2)
		api.add_folio_charge(guest_folio(res.name), "Misc", "Minibar", 20)
		card = cp.card_due(res.name)
		self.assertEqual((card, self.listed(res.name)["amount"]), (250.0, 250.0))  # Today
		cp.mark_card_declined(res.name)
		said = frappe.get_all("Agent Action Log", filters={"reference_name": res.name, "action_type": "virtual_card_declined"},
		                      pluck="rationale")
		self.assertEqual(len(said), 1)
		self.assertIn("250", said[0])  # the log
		c = self.collection(res.name)
		self.assertEqual((c["state"], c["collector"], c["due"]), ("to_collect", "Virtual card", card))
		self.assertTrue(c["card_declined"])
		self.assertEqual(c["guest_owes"], 46.0)  # the tax 25 and the minibar's 21 (20 and its tax): the guest's own
		post_remaining_nights(frappe.get_doc("Reservation", res.name))
		ctx = checkout.checkout_context(res.name)
		own = round(sum(x["amount"] for x in ctx["collect"]), 2)  # what check-out charges the guest
		self.assertEqual((own, self.collection(res.name)["guest_owes"]), (46.0, 46.0))
		self.assertIn(f"{card:,.2f}", next(n["message"] for n in ctx["notices"] if n["code"] == "virtual_card_declined"))
		api.add_folio_payment(guest_folio(res.name), "Cash", own, reference="UT HR557c")
		api.check_out(res.name)
		c = self.collection(res.name)
		self.assertEqual((c["due"], c["guest_owes"]), (card, 0.0))  # gone: the card's part, to be claimed still

	def test_94a_one_that_left_with_its_card_to_charge_stays_to_collect_and_then_to_give_back(self):
		"""94A: con la tarjeta virtual sin cobrar, el huésped paga la estancia en efectivo y sale: lo de la tarjeta desaparecía de
		«Por cobrar» y nadie decía que lo suyo se le devuelve (D-HR-170). Sigue ahí hasta cobrarla, y luego lo del huésped, también
		con la cuenta facturada. Una que salió antes (sin la marca) no se pide."""
		for invoiced in (False, True):
			with self.subTest(invoiced=invoiced):
				frappe.db.savepoint("ut_94a")
				res = self.net(channel="Booking.com", room=self.room)
				card = cp.card_due(res.name)
				folio = guest_folio(res.name)
				from kamra.folio import post_remaining_nights
				post_remaining_nights(res)
				api.add_folio_payment(folio, "Cash", float(frappe.db.get_value("Folio", folio, "balance")), reference="UT 94A")
				out = api.check_out(res.name)
				self.assertEqual(frappe.db.get_value("Reservation", res.name, "status"), "Checked Out")
				self.assertIn("goes back to the guest", " ".join(out["give_back"]))
				if invoiced:
					api.close_folio(folio)
				row, c = self.listed(res.name), self.collection(res.name)
				self.assertEqual((row["state"], row["collector"], row["amount"]), ("left", "Virtual card", card))
				self.assertEqual((c["state"], c["due"], c["guest_refund"]), ("to_collect", card, card))
				bill = api.folio_invoice(folio)["stay"]
				self.assertEqual((bill["virtual_card_due"], bill["card_left"]), (card, True))
				left_on = frappe.db.get_value("Reservation", res.name, cp.CARD_LEFT_ON)
				frappe.db.set_value("Reservation", res.name, cp.CARD_LEFT_ON, None)
				self.assertIsNone(self.listed(res.name))
				frappe.db.set_value("Reservation", res.name, cp.CARD_LEFT_ON, left_on)
				self.charge_card(res, card)
				row, c = self.listed(res.name), self.collection(res.name)
				self.assertEqual((row["state"], row["amount"], row["parts"]["guest"]), ("refund", card, card))
				self.assertEqual((c["state"], c["refund"]), ("refund_due", card))
				api.refund_folio_payment(folio, card, "Cash", "UT 94A")
				self.assertIsNone(self.listed(res.name))
				self.assertEqual(self.collection(res.name)["state"], "collected")
				frappe.db.rollback(save_point="ut_94a")

	def test_94a_one_whose_card_was_charged_leaves_nothing_to_collect(self):
		res = self.net(channel="Booking.com", room=self.room)
		from kamra.folio import post_remaining_nights
		post_remaining_nights(res)
		self.charge_card(res, cp.card_due(res.name))
		if (own := float(frappe.db.get_value("Folio", guest_folio(res.name), "balance"))) > 0:
			api.add_folio_payment(guest_folio(res.name), "Cash", own, reference="UT 94A")
		self.assertNotIn("give_back", api.check_out(res.name))
		self.assertIsNone(frappe.db.get_value("Reservation", res.name, cp.CARD_LEFT_ON))
		self.assertIsNone(self.listed(res.name))

	def test_110e_what_is_over_on_the_bill_of_one_that_left_goes_back_to_its_guest(self):
		"""110E: el cargo de 40 que el huésped pagó se anula, se corrige o se descuenta cuando ya salió: su cuenta quedaba a su
		favor y ni la ficha ni «Por cobrar» lo decían. Lo dicen las dos hasta devolverlo. Una noche que pagó la plataforma, o su
		tarjeta virtual, no es suya y no se ofrece."""
		from kamra.folio import post_allowance, post_remaining_nights, void_charge

		def row_of(folio, **what):
			return frappe.db.get_value("Folio Charge", {"parent": folio, **what}, "name")

		undo = {"void": (40.0, lambda f: void_charge(f, row_of(f, description="UT 110E"), "UT")),
		        "lower": (30.0, lambda f: api.correct_folio_charge(f, row_of(f, description="UT 110E"), "UT", amount=10)),
		        "discount": (10.0, lambda f: post_allowance(f, 10, "UT")),
		        "night": (0.0, lambda f: void_charge(f, row_of(f, charge_type="Room"), "UT"))}
		for collector in ("Hotel", "OTA", "Virtual card"):
			for how, (back, change) in undo.items():
				with self.subTest(collector=collector, how=how):
					frappe.db.savepoint("ut_110e")
					res = self.net(nights=1, channel="Booking.com")
					frappe.db.set_value("Reservation", res.name, "ota_collect", collector)
					api.check_in(res.name, room=self.room)
					self.same_day(res.name)
					res.reload()
					folio = guest_folio(res.name)
					api.add_folio_charge(folio, "Misc", "UT 110E", 40)
					post_remaining_nights(res)
					if collector == "Virtual card":
						self.charge_card(res, cp.card_due(res.name))
					if (own := float(frappe.db.get_value("Folio", folio, "balance"))) > 0:
						api.add_folio_payment(folio, "Cash", own, reference="UT 110E")
					api.check_out(res.name)
					self.assertIsNone(self.listed(res.name))
					change(folio)
					credit = -float(frappe.db.get_value("Folio", folio, "balance"))
					self.assertGreater(credit, 0)
					if how == "night" and collector == "Hotel":
						back = credit  # the guest paid it all
					row, c = self.listed(res.name), self.collection(res.name)
					self.assertEqual((row and (row["state"], row["amount"]), c["refund"]), (("refund", back) if back else None, back))
					if back:
						money = api.reservation_detail(res.name)["money"]
						self.assertEqual(round(money["paid"] - money["total"], 2), back)
						if collector == "Virtual card":  # to the guest, never to the platform's card
							self.assertEqual((row["parts"], c["refund_parts"]), ({"card": 0.0, "guest": back},) * 2)
						api.refund_folio_payment(folio, back, "Cash", "UT 110E")
						self.assertEqual((self.listed(res.name), self.collection(res.name)["refund"]), (None, 0.0))
						with self.assertRaises(frappe.ValidationError):
							api.refund_folio_payment(folio, back, "Cash", "UT 110E")
					frappe.db.rollback(save_point="ut_110e")

	def test_hr557_b_one_whose_card_did_not_go_through_takes_no_place_in_todays_cap(self):
		# two no-shows of the card's that the guest paid in cash: with room for one, the older one, said not to
		# have gone through, no longer holds the place for good against the one still to charge
		old, _x = self.guests_money("Booking.com", "no_show", "Cash")
		new, _y = self.guests_money("Booking.com", "no_show", "Cash")
		with patch.object(cp, "LIST_CAP", 1):
			self.assertEqual([r["name"] for r in cp.to_collect(PROP)["rows"] if r["name"] in (old.name, new.name)], [old.name])
			cp.mark_card_declined(old.name)
			self.assertEqual([r["name"] for r in cp.to_collect(PROP)["rows"] if r["name"] in (old.name, new.name)], [new.name])

	def test_hr557_c_once_marked_the_card_that_goes_through_is_charged_as_ever(self):
		for channel, first in self.each_card():
			with self.subTest(channel=channel, first=first):
				res, paid = self.guests_money(channel, "no_show", "Cash")
				card = cp.card_due(res.name)
				cp.mark_card_declined(res.name)
				# it went through after all (or the platform paid it, recorded as the card's): as without the mark,
				# the guest is given back all they paid, on the page and Today
				self.then_the_card(res, card, paid)
				self.assertIsNone(self.collection(res.name)["card_declined"])
				res.db_set("status", "Cancelled", update_modified=False)

	def test_hr557_d_only_whoever_may_charge_the_card_says_it_did_not_go_through(self):
		res, _paid = self.guests_money("Booking.com", "no_show", "Cash")
		revenue = ensure_user("ut.hr557.revenue@test.local", ["Revenue Manager"])
		desk = ensure_user("ut.hr557.desk@test.local", ["Front Desk"])
		frappe.set_user(revenue)  # nosemgrep: frappe-setuser -- the role under test
		try:
			with self.assertRaises(frappe.PermissionError):
				cp.mark_card_declined(res.name)
		finally:
			frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- back to the fixture user
		self.assertIsNone(frappe.db.get_value("Reservation", res.name, cp.CARD_DECLINED_ON))
		frappe.set_user(desk)  # nosemgrep: frappe-setuser -- the role under test
		try:
			cp.mark_card_declined(res.name)
		finally:
			frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- back to the fixture user
		self.assertEqual(frappe.db.get_value("Reservation", res.name, cp.CARD_DECLINED_BY), desk)
		# never the AI concierge, though its role may bill (as Caja Mayor): nor to say it, nor to take it back
		agent = ensure_user("ut.hr557.agent@test.local", ["Kamra Agent"])
		self.assertIn("Kamra Agent", cp.mark_card_declined._kamra_roles)
		frappe.set_user(agent)  # nosemgrep: frappe-setuser -- the role under test
		try:
			for declined in (0, 1):
				with self.assertRaises(frappe.PermissionError):
					cp.mark_card_declined(res.name, declined)
		finally:
			frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- back to the fixture user
		self.assertEqual(frappe.db.get_value("Reservation", res.name, cp.CARD_DECLINED_BY), desk)
		# never on one whose card owes nothing, nor one to come
		frappe.db.set_value("Reservation", res.name, {cp.CARD_DECLINED_BY: None, cp.CARD_DECLINED_ON: None})
		self.charge_card(res, cp.card_due(res.name))
		with self.assertRaises(frappe.ValidationError):
			cp.mark_card_declined(res.name)
		ahead = self.net(channel="Booking.com", arrive_in=30)
		with self.assertRaises(frappe.ValidationError):
			cp.mark_card_declined(ahead.name)

	def rows_of(self, *names):
		"""[(booking, state, amount, whether it is what its group owes)]: what «Por cobrar» says of these, in its order."""
		frappe.local.document_cache = {}
		return [(r["name"], r["state"], r["amount"], bool(r.get("group"))) for r in cp.to_collect(PROP)["rows"] if r["name"] in names]

	def test_96b_a_what_a_group_still_owes_is_listed_once_with_several_in_house(self):
		"""The main room pays them all: with two in, both pages said «The group owes» and the list nothing."""
		make_room(PROP, self.rt, "382")
		main, other, gone = (self.book("property", "credit_card", 0).name for _ in range(3))
		names = (main, other, gone)
		group = frappe.get_doc({"doctype": "Group Booking", "property": PROP, "group_name": "UT 96B", "status": "Confirmed",
		                        "master_reservation": main, "master_pays": "Room only"})
		group.insert(ignore_permissions=True, ignore_mandatory=True)
		frappe.db.set_value("Reservation", {"name": ("in", names)}, "group_booking", group.name)
		fee = flt(self.cancel(frappe.get_doc("Reservation", gone)).cancellation_fee)
		self.assertGreater(fee, 0)
		unpaid = (gone, "cancelled", fee, False)  # its own row asks it, and the group's does not again
		api.check_in(other, room=self.room2)
		self.assertCountEqual(self.rows_of(*names), [(main, "arrival", 2000.0, False), unpaid])  # to come, its own figure says it
		api.check_in(main, room=self.room)
		self.assertCountEqual(self.rows_of(*names), [(main, "in_house", 2000.0, True), unpaid])
		row = next(r for r in cp.to_collect(PROP)["rows"] if r["group"])
		self.assertEqual((row["folio"], row["collector"]), (None, "Hotel"))
		api.add_folio_charge(guest_folio(main), "Misc", "Minibar", 40)
		own = api._stay_balance(main)["due"]
		api.add_folio_payment(open_group_folio(group.name), "Cash", 700, kind="Payment")
		self.assertCountEqual(self.rows_of(*names), [(main, "in_house", own, False), (main, "in_house", 1300.0, True), unpaid])
		# what its mate left in Caja Mayor for the others pays it too, as each page says
		caja = {other: {"whole": False, "amount": 300.0, "slack": 0.01, "by": "Caja Mayor CM-96B"}}
		with patch("kamra.reservation_state.paid_outside_bills_of", side_effect=lambda names, ask=False: {
				n: dict(caja[n]) for n in names if n in caja}):
			self.assertEqual(api.reservation_detail(other)["money"]["group_owes"], 1000.0 + fee)
			self.assertCountEqual(self.rows_of(*names), [(main, "in_house", own, False), (main, "in_house", 1000.0, True), unpaid])
		# it is told on the one that leaves last
		frappe.db.set_value("Reservation", main, "check_out_date", add_days(self.today, 1))
		self.assertEqual([r[0] for r in self.rows_of(*names) if r[3]], [other])
		frappe.db.set_value("Reservation", main, "status", "Checked Out")  # only one left: its own figure says it
		self.assertFalse([r for r in self.rows_of(*names) if r[3]])

	def test_96b_b_what_a_platforms_guest_left_over_in_caja_is_listed_till_they_leave(self):
		"""A stay its platform collects: 100 of extras paid in Caja Mayor and 60 more on its bill. Its page, «Hoy» and its
		check-out said 60 to give back, and the list nothing; nor with all its nights on the bill, the day it leaves."""
		name = self.book("ota", "bank_transfer", 0, channel="Airbnb").name
		api.check_in(name, room=self.room)
		self.assertEqual(self.rows_of(name), [])
		api.add_folio_charge(guest_folio(name), "Misc", "Traslado", 100)
		owed = api._stay_balance(name)["due"]
		api.add_folio_payment(guest_folio(name), "Cash", 60, kind="Payment")
		caja = {name: {"whole": True, "amount": None, "slack": 0.0, "by": "Caja Mayor CM-96B", "upto": owed, "keeps": owed}}
		with patch("kamra.reservation_state.paid_outside_bills_of", side_effect=lambda names, ask=False: {
				n: dict(caja[n]) for n in names if n in caja}):
			for nights in ("to post", "posted"):
				with self.subTest(nights=nights):
					self.assertEqual(api.reservation_detail(name)["money"]["outside"]["over"]["amount"], 60.0)
					self.assertEqual(self.rows_of(name), [(name, "refund", 60.0, False)])
				post_remaining_nights(frappe.get_doc("Reservation", name))


K1 = "UT 68K1 Tarjeta y huesped"
K1_DAYS = ("folio", "business_date", "ledger", "checkin", "checkout", "api", "night_audit", "channel_payments")


class CardAndGuestApartTestCase(AuditTestCase):
	"""68-K1 (INV-67a 1, 4 y 7; la alargada en casa de INV-67b; el 8 con «None»): la ficha y «Pago» de una reserva con
	tarjeta virtual dicen lo mismo que la salida, la tarjeta y el huésped por separado. Lo que la app de Caja Mayor dice de
	cada reserva (el gancho kamra_paid_outside_bills_of) va a mano, con la forma que le da `kamra_uy.caja.saldo`: «Sí» (la
	tarjeta), «No» (dinero del huésped), suelta (`whole`) o de un grupo (`amount`, su importe)."""

	properties = (K1,)

	def setUp(self):
		super().setUp()
		from kamra.tests.audit_fixtures import d
		self.d = d
		make_property(K1, currency="USD", advance_percent=100, registration_fee=0, cleaning_fee=0, free_cancel_days=30,
		              cancellation_fee="Full Stay", no_show_charge="Full Stay", waive_no_show_fee_for_ota=0,
		              business_date=d(0), deposit_pct=100)
		self.rt = make_room_type(K1, "K1A", base_price=145, adults_capacity=2, max_extra_beds=1)
		self.room, self.room2 = make_room(K1, self.rt, "K1A1"), make_room(K1, self.rt, "K1A2")
		self.now = 0
		for m in K1_DAYS:
			try:
				self._stack.enter_context(patch(f"kamra.{m}.nowdate", side_effect=lambda: d(self.now)))
			except AttributeError:
				pass
		self.day(0)
		self.caja: dict = {}  # {reserva: lo que dice Caja Mayor de ella}
		self._stack.enter_context(patch("kamra.reservation_state.paid_outside_bills_of", side_effect=lambda names, ask=False: {
			n: dict(self.caja[n]) for n in names if n in self.caja}))

	def day(self, n: int) -> None:
		self.now = n
		frappe.db.set_value("Property", K1, "business_date", self.d(n))
		frappe.clear_document_cache("Property", K1)

	def booking(self, nights: int = 2, total: float = 200, extra: float = 0, arrive: int = 0) -> str:
		"""Booking con tarjeta virtual, `total` por `nights` noches; con `extra`, un huésped de más por noche."""
		more = {"over_capacity_guests": 1, "over_capacity_charge": extra, "over_capacity_reason": "UT"} if extra else {}
		x = api.create_booking(property=K1, room_type=self.rt, check_in_date=self.d(arrive),
		                       check_out_date=self.d(arrive + nights), guest_name="UT K1",
		                       phone=f"+5989967{frappe.generate_hash(length=4).encode().hex()[:4]}", adults=2,
		                       assign_room=0, booked_via="Booking.com", ota_ref=f"UTK1-{frappe.generate_hash(length=8)}",
		                       ota_total=total, ota_commission_pct=15, **more)["reservation"]
		# with the dates and the total the platform sold (as one from the channel has them): a night the hotel adds is
		# not the card's
		frappe.db.set_value("Reservation", x, {"ota_collect": "Virtual card", "is_pay_at_hotel": 0, "ota_sent": json.dumps(
			{"check_in": self.d(arrive), "check_out": self.d(arrive + nights), "total": total, "currency": "USD"})})
		return x

	def direct(self, nights: int = 1) -> str:
		return api.create_booking(property=K1, room_type=self.rt, check_in_date=self.d(0), check_out_date=self.d(nights),
		                          guest_name="UT K1 B", phone=f"+5989968{frappe.generate_hash(length=4).encode().hex()[:4]}",
		                          adults=2, assign_room=0)["reservation"]

	def group(self, main: str, other: str) -> str:
		g = frappe.get_doc({"doctype": "Group Booking", "property": K1, "group_name": "UT K1", "status": "Confirmed",
		                    "master_pays": "Room only", "master_reservation": main}).insert(
			ignore_permissions=True, ignore_mandatory=True).name
		for name in (main, other):
			frappe.db.set_value("Reservation", name, "group_booking", g)
		frappe.local.document_cache = {}
		return g

	def card_said(self, x: str, group: bool = False) -> None:
		"""La tarjeta virtual, 200, cobrada en el POS de Caja Mayor con «Sí»; nada cobrado aún a la tarjeta en las cuentas
		(`card_unspent`, con `card_slack` el redondeo de la app: lo que vuelve a la tarjeta, 68N-5)."""
		self.caja[x] = {"whole": not group, "amount": 200.0 if group else None, "slack": 0.01 if group else 0.0,
		                "by": "Caja Mayor CM-K1", "card": True, "card_unspent": 200.0, "card_slack": 1.0}

	def page(self, x: str) -> tuple[dict, dict]:
		got = api.reservation_detail(x)
		return got["money"], got["collection"]

	def test_k1_in_house_lengthened_the_card_and_the_guest_apart(self):
		"""P3A (RES-2026-01581): 200 a la tarjeta por 2 noches y la noche que añade el hotel en casa, 145. La ficha y «Pago»
		decían 345 a la tarjeta; dicen tarjeta 200 · huésped 145, como la salida."""
		x = self.booking()
		api.check_in(x, room=self.room)
		api.amend_stay(x, self.d(0), self.d(3), confirm_price=1)
		money, c = self.page(x)
		self.assertEqual(round(money["due"], 2), 345.0)
		self.assertEqual((c["state"], c["collector"], c["due"], c["guest_owes"]), ("to_collect", "Virtual card", 200.0, 145.0))
		dep = deposit_state(frappe.get_doc("Reservation", x))
		self.assertEqual((dep["card_due"], dep["guest_due"]), (200.0, 145.0))
		post_remaining_nights(frappe.get_doc("Reservation", x))
		ctx = checkout.checkout_context(x)  # the check-out's split: of what it collects, the card's part and the guest's
		card = ctx["virtual_card"]["amount"]
		self.assertEqual((card, round(sum(y["amount"] for y in ctx["collect"]) - card, 2)), (200.0, 145.0))

	def test_k1_to_come_with_an_extra_guest_and_cleaning_the_card_and_the_guest_apart(self):
		"""L67-p-1: tarjeta 200 por 3 noches, huésped de más 3 × 30 y limpieza 40, confirmada: la ficha decía 330 a la
		tarjeta; dice 200 a la tarjeta y 130 del huésped, la cifra de «Por cobrar» y de «Pago»."""
		frappe.db.set_value("Property", K1, "cleaning_fee", 40)
		frappe.clear_document_cache("Property", K1)
		x = self.booking(nights=3, extra=30, arrive=1)
		money, c = self.page(x)
		self.assertEqual(round(money["due"], 2), 330.0)
		self.assertEqual((c["state"], c["collector"], c["due"], c["guest_owes"]), ("to_collect", "Virtual card", 200.0, 130.0))
		self.assertEqual(next(r["amount"] for r in cp.to_collect(K1)["rows"] if r["name"] == x), 200.0)  # «Por cobrar»
		dep = deposit_state(frappe.get_doc("Reservation", x))
		self.assertEqual((dep["card_due"], dep["guest_due"]), (200.0, 130.0))

	def test_k1_to_come_the_guests_own_money_in_caja_counts_on_pago(self):
		"""L67-d2-1 (caso N): tarjeta 200 y lo del huésped, 142 (huésped de más 3 × 30 y limpieza 52), pagado en Caja con
		«No», antes de llegar: «Pago» daba pagado 0 y debe 342 y dejaba cobrar; da pagado 142 y debe 200 (la tarjeta), como
		la ficha. Con la tarjeta cobrada después, nada que cobrar."""
		frappe.db.set_value("Property", K1, "cleaning_fee", 52)
		frappe.clear_document_cache("Property", K1)
		x = self.booking(nights=3, extra=30, arrive=1)
		self.caja[x] = {"whole": True, "amount": 142.0, "slack": 0.0, "by": "Caja Mayor CM-K1", "card": False,
		                "paid": 142.0, "given": 0.0, "movement": "CM-K1", "currency": "USD", "symbol": "US$", "per": 1.0}
		_money, c = self.page(x)
		self.assertEqual((c["due"], c["guest_owes"]), (200.0, 0.0))
		dep = deposit_state(frappe.get_doc("Reservation", x))
		self.assertEqual((dep["paid"], dep["due"], dep["card_due"], dep["guest_due"], dep["can_take"]),
		                 (142.0, 200.0, 200.0, 0.0, True))
		api.add_folio_payment(open_folio(frappe.get_doc("Reservation", x)), "Card", 200, kind="Payment",
		                      idempotency_key=f"{cp.VIRTUAL_CARD_KEY}ut{frappe.generate_hash(length=8)}")
		dep = deposit_state(frappe.get_doc("Reservation", x))
		self.assertEqual((dep["due"], dep["can_take"]), (0.0, False))

	def test_k1_to_come_with_no_advance_the_guests_own_money_in_caja_leaves_the_card_to_charge(self):
		"""C3 del cruce: lo mismo con anticipo del 0 % y el huésped de más (90) pagado en Caja con «No»: «Pago» cerraba el
		cobro (debe 0, `can_take` False) mientras la ficha pedía 200 a la tarjeta; deja cobrar la tarjeta, 200."""
		frappe.db.set_value("Property", K1, "advance_percent", 0)
		frappe.clear_document_cache("Property", K1)
		x = self.booking(nights=3, extra=30, arrive=1)
		self.caja[x] = {"whole": True, "amount": 90.0, "slack": 0.0, "by": "Caja Mayor CM-K1", "card": False,
		                "paid": 90.0, "given": 0.0, "movement": "CM-K1", "currency": "USD", "symbol": "US$", "per": 1.0}
		_money, c = self.page(x)
		self.assertEqual((c["due"], c["guest_owes"]), (200.0, 0.0))
		dep = deposit_state(frappe.get_doc("Reservation", x))
		self.assertEqual((dep["card_due"], dep["guest_due"], dep["can_take"]), (200.0, 0.0, True))

	def test_k1_shortened_with_the_card_in_caja_gives_back_what_the_guest_paid_over(self):
		"""La tarjeta, 200 por 3 noches, cobrada en Caja con «Sí» y el huésped de más (90) en efectivo en Kamra, acortada
		antes de llegar a 2 (la tarjeta, 133,34; el huésped, 60): la ficha decía Caja 103,34 y nada que devolver; dice Caja
		133,34 y devolver 30 al huésped, como la salida (kamra_uy, test_tarjeta_acortada (1))."""
		x = self.booking(nights=3, extra=30)
		self.card_said(x)
		api.record_advance(x, 90, "Cash")
		api.amend_stay(x, self.d(0), self.d(2), confirm_price=1)
		money, c = self.page(x)
		self.assertEqual(money["outside"]["amount"], 133.34)
		self.assertEqual((c["state"], c["refund"], c["guest_refund"]), ("refund_due", 30.0, 30.0))

	def test_k1_group_main_card_in_caja_shortened_tells_the_check_outs_figures(self):
		"""G4A (L67-d3-1): la principal de un grupo, tarjeta 200 por 3 noches cobrada en Caja con «Sí», lo del huésped (130:
		limpieza 40 y huésped de más 3 × 30) en Kamra, acortada antes de llegar a 1 noche (136,67): la ficha decía Caja 6,67
		y devolver 0; dice Caja 66,67, devolver 60 al huésped y 133,33 a la tarjeta, las cifras de la salida."""
		frappe.db.set_value("Property", K1, "cleaning_fee", 40)
		frappe.clear_document_cache("Property", K1)
		x = self.booking(nights=3, extra=30)
		other = self.direct()
		api.record_advance(other, 145, "Cash")
		self.group(x, other)
		self.card_said(x, group=True)
		api.record_advance(x, 130, "Cash")
		api.amend_stay(x, self.d(0), self.d(1), confirm_price=1)
		for when in ("to come", "in house"):
			with self.subTest(when=when):
				if when == "in house":
					api.check_in(x, room=self.room)
				money, c = self.page(x)
				self.assertEqual((money["outside"]["amount"], money["outside"].get("card_back")), (66.67, 133.33))
				self.assertEqual((c["state"], c["refund"], c["guest_refund"]), ("refund_due", 60.0, 60.0))

	def test_k1_group_main_card_in_caja_lengthened_then_leaving_early_with_none(self):
		"""El 8 con «None» (RES-2026-01589): la principal de un grupo, tarjeta 200 por 2 noches cobrada en Caja con «Sí»,
		alargada en casa a 4. (i) La ficha da por pagado en Caja lo que vendió la plataforma; las 2 noches que añadió el hotel
		(2 × 145) y lo tecleado (20) los sigue debiendo el huésped (D-HR-181, 68K: antes el «Sí» pagaba también las noches).
		(ii) Recepción cobra 200 en efectivo y sale antes con «None» (total 220): la ficha decía Caja 20 y devolver 0; dice
		Caja 200 y devolver 180, como la salida (saldo.py, 67F)."""
		set_setting(K1, "early_departure_fee", "None")
		x = self.booking()
		other = self.direct()
		api.record_advance(other, 145, "Cash")
		self.group(x, other)
		self.card_said(x, group=True)
		api.check_in(x, room=self.room)
		api.amend_stay(x, self.d(0), self.d(4), confirm_price=1)
		api.add_folio_charge(guest_folio(x), "Misc", "Minibar", 20)
		typed = round(float(frappe.db.get_value("Folio Charge", {"parent": guest_folio(x), "description": "Minibar"}, "total")), 2)
		money, c = self.page(x)
		total = round(money["total"], 2)
		self.assertEqual((money["outside"]["amount"], round(money["due"], 2)), (round(total - typed - 290, 2), typed + 290))  # (i)
		api.add_folio_payment(guest_folio(x), "Cash", 200, kind="Payment")
		api.early_departure(x, "UT")
		money, c = self.page(x)
		self.assertEqual(round(money["total"], 2), round(200 + typed, 2))  # the card's 200 and the minibar
		self.assertEqual(money["outside"]["amount"], 200.0)
		back = round(200 - typed, 2)  # the guest's cash, but what they owe of their own
		self.assertEqual((c["state"], c["refund"], c["guest_refund"]), ("refund_due", back, back))

	def test_k2_a_loose_movement_settles_what_was_owed_and_tells_what_is_left_in_caja(self):
		"""68J-K (5 y 6 de INV-67a): un movimiento suelto de Caja Mayor (sin grupo ni tarjeta virtual) salda lo que debía la
		reserva cuando se le puso el monto (`upto`) y nada más; lo que su dinero aún cubre (`keeps`) más allá de lo que se
		debe, «sobran», como la salida de 68J (saldo._loose_over). La ficha lo saldaba todo y nunca decía «sobran»."""
		x = self.direct(nights=3)
		owed = round(flt(self.page(x)[0]["due"]), 2)  # 3 noches de 145
		self.assertEqual(owed, 435.0)

		def said(upto, keeps, slack=0.01):
			self.caja[x] = {"whole": True, "amount": None, "slack": 0.0, "by": "Caja Mayor CM-K2", "card": None,
			                "upto": upto, "keeps": keeps, "keeps_slack": slack}
			frappe.local.document_cache = {}
			money = self.page(x)[0]
			dep = deposit_state(frappe.get_doc("Reservation", x))
			o, p = money.get("outside") or {}, dep.get("outside") or {}
			return (round(flt(money["due"]), 2), o.get("amount"), (o.get("over") or {}).get("amount"),
			        round(flt(dep["due"]), 2), (p.get("over") or {}).get("amount"))

		with self.subTest("la cuenta subió 30 después del monto (5): se piden"):
			self.assertEqual(said(owed - 30, owed - 30), (30.0, 405.0, None, 30.0, None))
		with self.subTest("lo que debía, entero: nada que pedir ni que sobre"):
			self.assertEqual(said(owed, owed), (0.0, 435.0, None, 0.0, None))
		api.amend_stay(x, self.d(0), self.d(1), confirm_price=1)  # acortada antes de llegar a 1 noche (6)
		with self.subTest("acortada a 1 noche, importe = lo que debía: sobran 290"):
			self.assertEqual(said(owed, owed), (0.0, 145.0, 290.0, 0.0, 290.0))
		with self.subTest("importe menor (150): sobran 5"):
			self.assertEqual(said(owed, 150.0), (0.0, 145.0, 5.0, 0.0, 5.0))
		with self.subTest("importe menor (140): nada sobra (HR-511, el dinero que entró)"):
			self.assertEqual(said(owed, 140.0), (0.0, 145.0, None, 0.0, None))
		with self.subTest("lo que sobra cabe en el redondeo o el cambio: no se dice"):
			self.assertEqual(said(owed, 150.0, slack=6.0), (0.0, 145.0, None, 0.0, None))
		with self.subTest("sin `keeps` (sin la cotización guardada o de antes): no se dice"):
			self.assertEqual(said(owed, None), (0.0, 145.0, None, 0.0, None))

	def test_k2_in_a_group_with_no_main_the_card_in_caja_gives_back_what_the_check_out_gives_back(self):
		"""G3A en grupo (INV-67b §1, FIN-68J): un grupo sin principal; la tarjeta 200 por 3 noches cobrada en Caja con «Sí»,
		lo del huésped (130: limpieza 40 y huésped de más 3 × 30) en Kamra; la otra habitación, directa y por llegar, con su
		propio movimiento de Caja. Entra y se va el mismo día («All Nights»): la salida devuelve 60 al huésped y la ficha
		decía 0 (lo guardaba para lo que debe la otra); dice devolver 60."""
		frappe.db.set_value("Property", K1, "cleaning_fee", 40)
		frappe.clear_document_cache("Property", K1)
		x = self.booking(nights=3, extra=30)
		other = self.direct(nights=3)
		g = frappe.get_doc({"doctype": "Group Booking", "property": K1, "group_name": "UT K2 G3A", "status": "Confirmed"}).insert(
			ignore_permissions=True, ignore_mandatory=True).name
		for name in (x, other):
			frappe.db.set_value("Reservation", name, "group_booking", g)
		frappe.local.document_cache = {}
		self.card_said(x, group=True)
		self.caja[other] = {"whole": False, "amount": 300.0, "slack": 0.01, "by": "Caja Mayor CM-K3", "card": None}
		api.record_advance(x, 130, "Cash")
		api.check_in(x, room=self.room)
		checkout.apply_early_departure(x, "UT", "All Nights")
		money, c = self.page(x)
		self.assertEqual((round(flt(money["due"]), 2), money["outside"]["amount"]), (0.0, 200.0))
		self.assertEqual((c["state"], c["refund"], c["guest_refund"]), ("refund_due", 60.0, 60.0))
		# abierta la salida, la línea de la tarjeta de Caja ya está en su cuenta: lo mismo, 60 al huésped
		del self.caja[x]
		api.add_folio_payment(open_folio(frappe.get_doc("Reservation", x)), "Card", 200, kind="Payment",
		                      idempotency_key=f"{cp.VIRTUAL_CARD_KEY}ut{frappe.generate_hash(length=8)}")
		frappe.local.document_cache = {}
		money, c = self.page(x)
		self.assertEqual((round(flt(money["due"]), 2), round(flt(money["paid"]), 2)), (0.0, 330.0))
		self.assertEqual((c["state"], c["refund"], c["guest_refund"]), ("refund_due", 60.0, 60.0))

	def test_k3_the_card_in_caja_pays_what_the_platform_sold_and_the_guest_the_nights_the_hotel_added(self):
		"""68K (D-HR-181): la tarjeta, 200 por 2 noches, cobrada en Caja con «Sí»; el hotel añade una noche (145), antes de
		llegar o en casa, suelta o en un grupo: la ficha y «Pago» piden al huésped esa noche, y a la tarjeta nada (antes, el
		«Sí» la pagaba y nadie la pedía). Sin el total que vendió la plataforma, Kamra cuenta como de la tarjeta también la
		habitación de esa noche (_platform_took): no se le pide al huésped, que la pagaría dos veces."""
		for in_house in (False, True):
			for grouped in (False, True):
				for kept in (True, False):
					with self.subTest(in_house=in_house, group=grouped, total_kept=kept):
						frappe.db.savepoint("ut_68k")
						try:
							x = self.booking()
							if not kept:
								sent = json.loads(frappe.db.get_value("Reservation", x, "ota_sent"))
								sent.pop("total")
								frappe.db.set_value("Reservation", x, "ota_sent", json.dumps(sent))
							if grouped:
								other = self.direct()
								api.record_advance(other, 145, "Cash")
								self.group(x, other)
							self.card_said(x, group=grouped)
							if in_house:
								api.check_in(x, room=self.room)
							api.amend_stay(x, self.d(0), self.d(3), confirm_price=1)
							frappe.local.document_cache = {}
							self.assertEqual(round(cp.hotel_nights_due(frappe.get_doc("Reservation", x)), 2), 145.0 if kept else 0.0)
							money, c = self.page(x)
							asked = 145.0 if kept else 0.0
							self.assertEqual(round(flt(money["due"]), 2), asked)
							if kept:
								self.assertEqual((c["state"], c["collector"], c["due"]), ("to_collect", "Hotel", 145.0))
							else:
								self.assertNotEqual(c["state"], "to_collect")
							dep = deposit_state(frappe.get_doc("Reservation", x))
							self.assertEqual((dep["due"], dep.get("card_due")), (asked, 0.0))
						finally:
							frappe.db.rollback(save_point="ut_68k")
							frappe.local.document_cache = {}

	def apart(self, x: str, clean: float, pets: int) -> None:
		"""Lo que el hotel cobra aparte del precio de la plataforma: la limpieza (`clean`) y `pets` mascotas a 25 la estancia."""
		frappe.db.set_value("Property", K1, {"cleaning_fee": clean, "pets_allowed": 1 if pets else 0, "pet_charge": 25,
		                                     "pet_charge_basis": "Per stay"})
		frappe.clear_document_cache("Property", K1)
		self.addCleanup(frappe.clear_document_cache, "Property", K1)  # la caché no vuelve atrás con la base
		if pets:
			frappe.db.set_value("Reservation", x, "pets", pets)
		frappe.local.document_cache = {}

	def test_k4_the_card_in_caja_pays_what_the_platform_sold_and_the_guest_what_the_hotel_charges_apart(self):
		"""Revisión 68 (🔴 1): la tarjeta, 200 por 2 noches, cobrada en Caja con «Sí», y lo que el hotel cobra aparte del
		precio de la plataforma (la limpieza 40, una mascota 25, un huésped de más 2 × 30; cada uno solo y los tres), sin que
		el huésped haya pagado nada: la ficha y «Pago» se lo piden al huésped, antes de llegar o en casa, suelta o en un
		grupo, y a la tarjeta nada más. Antes, el «Sí» lo daba por pagado y nadie lo pedía. Lo que el huésped ya pagó en
		Kamra cuenta primero contra lo suyo; con una noche que añade el hotel (145 y su huésped de más), ese huésped de más
		no se cuenta dos veces."""
		cases = [(c, False, 0.0, False) for c in ("limpieza", "mascota", "huesped", "todo")]
		cases += [("todo", False, 50.0, False), ("todo", False, 0.0, True), ("todo", False, 50.0, True)]
		asked = {"limpieza": 40.0, "mascota": 25.0, "huesped": 60.0, "todo": 125.0}
		for what, _x, paid, added in cases:
			for in_house in (False, True):
				for grouped in (False, True):
					with self.subTest(apart=what, guest_paid=paid, hotel_added_a_night=added, in_house=in_house,
					                  group=grouped):
						frappe.db.savepoint("ut_68k2")
						try:
							x = self.booking(extra=30 if what in ("huesped", "todo") else 0)
							self.apart(x, 40 if what in ("limpieza", "todo") else 0, 1 if what in ("mascota", "todo") else 0)
							if grouped:
								other = self.direct()
								api.record_advance(other, 145, "Cash")
								self.group(x, other)
							self.card_said(x, group=grouped)
							if in_house:
								api.check_in(x, room=self.room)
							if added:
								api.amend_stay(x, self.d(0), self.d(3), confirm_price=1)
							if paid and in_house:
								api.add_folio_payment(open_folio(frappe.get_doc("Reservation", x)), "Cash", paid, kind="Payment")
							elif paid:
								api.record_advance(x, paid, "Cash")
							frappe.local.document_cache = {}
							owes = round(asked[what] + (175.0 if added else 0.0) - paid, 2)
							money, c = self.page(x)
							self.assertEqual(round(flt(money["due"]), 2), owes)
							self.assertEqual((c["state"], c["collector"], c["due"]), ("to_collect", "Hotel", owes))
							dep = deposit_state(frappe.get_doc("Reservation", x))
							self.assertEqual((dep["due"], dep.get("card_due")), (owes, 0.0))
							res = frappe.get_doc("Reservation", x)
							self.assertEqual(round(cp.charged_apart_due(res), 2), asked[what])
							self.assertEqual(round(cp.hotel_sales_due(res), 2), asked[what] + (175.0 if added else 0.0))
						finally:
							frappe.db.rollback(save_point="ut_68k2")
							frappe.local.document_cache = {}
