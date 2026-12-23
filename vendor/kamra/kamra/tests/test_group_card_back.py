# Copyright (c) 2026, HeyKoala and contributors
# For license information, please see license.txt

"""The main room of a group whose platform's virtual card was charged more than it
pays for once its stay was shortened, and another room of the group that does not
come. What the card brought over goes back to the card (card_paid_over): it does
not pay the other room's fee. It did (Position.payer_has counted it as the main
room's money), so check-out asked the guest for it to give it back to the card,
moved what they paid to that fee too and then did not let the main room leave."""

from __future__ import annotations

import uuid
from unittest.mock import patch

import frappe
from frappe.utils import flt

from kamra import api, channel_payments, checkout, night_audit
from kamra.folio import open_folio
from kamra.tests.audit_fixtures import AuditTestCase, d, make_property, make_room, make_room_type

PROP = "UT Group Card Back"
DAYS = ("folio", "business_date", "ledger", "checkin", "checkout", "api", "night_audit", "channel_payments")


class TestGroupCardBack(AuditTestCase):
	properties = (PROP,)

	def setUp(self):
		super().setUp()
		make_property(PROP, currency="USD", advance_percent=0, registration_fee=0, cleaning_fee=0,
		              free_cancel_days=30, cancellation_fee="Full Stay", no_show_charge="Full Stay",
		              waive_no_show_fee_for_ota=0, business_date=d(0))
		self.rt = make_room_type(PROP, "GCB", base_price=100, adults_capacity=2)
		self.room = make_room(PROP, self.rt, "GCB1")
		make_room(PROP, self.rt, "GCB2")
		self.now = 0
		for m in DAYS:
			try:
				self._stack.enter_context(patch(f"kamra.{m}.nowdate", side_effect=lambda: d(self.now)))
			except AttributeError:
				pass
		self.day(0)

	def day(self, n: int) -> None:
		self.now = n
		frappe.db.set_value("Property", PROP, "business_date", d(n))
		frappe.clear_document_cache("Property", PROP)

	def stay(self, **platform) -> str:
		return api.create_booking(property=PROP, room_type=self.rt, check_in_date=d(0), check_out_date=d(3),
		                          guest_name="UT Group Card Back", phone=f"+5989966{uuid.uuid4().int % 10000:04d}",
		                          adults=2, assign_room=0, **platform)["reservation"]

	def test_what_the_main_rooms_card_brought_over_goes_back_to_it_and_pays_no_fee(self):
		main = self.stay(booked_via="Booking.com", ota_ref=f"UTGCB-{uuid.uuid4().hex[:8]}", ota_total=200,
		                 ota_commission_pct=15)
		frappe.db.set_value("Reservation", main, {"ota_collect": "Virtual card", "is_pay_at_hotel": 0})
		other = self.stay()  # direct, 300, unpaid
		group = frappe.get_doc({"doctype": "Group Booking", "property": PROP, "group_name": "UT Group Card Back",
		                        "status": "Confirmed", "master_pays": "Room only", "master_reservation": main}
		                       ).insert(ignore_permissions=True, ignore_mandatory=True).name
		for name in (main, other):
			frappe.db.set_value("Reservation", name, "group_booking", group)
		frappe.local.document_cache = {}
		api.add_folio_payment(open_folio(frappe.get_doc("Reservation", main)), "Card", 200, kind="Payment",
		                      idempotency_key=f"virtual-card:ut{uuid.uuid4().hex[:8]}")
		api.amend_stay(main, d(0), d(2), confirm_price=1)  # the card pays 133,34 now: 66,66 go back to it
		api.check_in(main, room=self.room)
		self.day(1)
		night_audit.eod_mark_no_show(other)  # its fee: 300
		fee = frappe.db.get_value("Folio", {"reservation": other, "folio_type": "Guest"}, "name")
		self.assertEqual(round(flt(frappe.db.get_value("Folio", fee, "balance")), 2), 300.0)  # took the card's 66,66
		self.day(2)
		ctx = checkout.checkout_context(main)
		# it asked the guest 66,66 to give them back to the card, and then moved them to the fee
		self.assertEqual(([round(y["amount"], 2) for y in ctx["collect"]],
		                  [(round(y["amount"], 2), y["kind"]) for y in ctx["refunds"]]), ([], [(66.66, "virtual_card")]))
		for y in ctx["refunds"]:
			api.refund_folio_payment(y["folio"], y["amount"], y["mode"], "UT")
		api.check_out(main)  # did not let it leave: 66,66 still owed
		self.assertEqual(round(flt(frappe.db.get_value("Folio", {"reservation": main, "folio_type": "Guest"},
		                                               "balance")), 2), 0.0)
		self.assertEqual(round(channel_payments.card_paid_over(
			frappe.get_doc("Reservation", main), channel_payments._guest_payments(frappe.get_doc("Reservation", main))), 2),
			0.0)
