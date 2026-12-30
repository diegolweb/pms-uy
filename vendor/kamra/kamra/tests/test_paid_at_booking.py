"""«Pagado al reservar» of a booking the platform collects (lote 42): the
reservations list (channel_payments.paid_at_booking_of) and the registration
card show what the platform took (_platform_took), never the booking's total
with the tax the hotel added after, and what the hotel took otherwise. One the
user may not read is left out."""
from __future__ import annotations

import frappe
from frappe.utils import add_days, getdate, nowdate

from kamra import api
from kamra import channel_manager as cm
from kamra import channel_payments as cp
from kamra.channels import channex
from kamra.tests.audit_fixtures import AuditTestCase, ensure_user, make_property, make_room, make_room_type

PROP = "UT Pagado al reservar"
OTHER = "UT Pagado al reservar Otro"


class PaidAtBookingTestCase(AuditTestCase):
	properties = (PROP, OTHER)

	def setUp(self):
		super().setUp()
		make_property(PROP, free_cancel_days=5, cancellation_fee="First Night",
		              no_show_charge="First Night", waive_no_show_fee_for_ota=1)
		make_property(OTHER)
		self.currency = frappe.db.get_value("Property", PROP, "currency")
		self.rt = make_room_type(PROP, "HPAB", base_price=1000)
		self.room = make_room(PROP, self.rt, "490")
		self.conn = frappe.get_doc({"doctype": "Channel Manager Connection", "property": PROP,
			"provider": "AioSell", "active": 1, "external_property_id": "hrpab"}).insert(
			ignore_permissions=True)
		frappe.get_doc({"doctype": "Channel Room Mapping", "connection": self.conn.name,
			"room_type": self.rt, "external_room_id": "hpab"}).insert(ignore_permissions=True)
		self.today = getdate(nowdate())

	def book(self, collect, ptype, arrive_in, nights=2, rate=500):
		"""An Airbnb revision through the channel path, as test_channel_payments_flow books."""
		ref = "HPAB-" + frappe.generate_hash(length=8)
		ci = add_days(self.today, arrive_in)
		rev = {"id": "rev-" + ref, "ota_reservation_code": ref, "ota_name": "Airbnb",
			"status": "new", "amount": f"{rate * nights:.2f}", "currency": self.currency,
			"payment_collect": collect, "payment_type": ptype,
			"customer": {"name": "UT", "surname": "Pagado"},
			"rooms": [{"checkin_date": str(ci), "checkout_date": str(add_days(ci, nights)),
			           "room_type_id": "hpab", "rate_plan_id": "rp", "amount": f"{rate * nights:.2f}",
			           "days": {str(add_days(ci, i)): f"{rate:.2f}" for i in range(nights)},
			           "occupancy": {"adults": 2, "children": 0},
			           "meta": {"cancel_penalties": [{"amount": "0.00", "from": f"{self.today}T00:00:00"}]}}]}
		for e in channex.revision_events(rev):
			out = cm._apply_event(self.conn, e)
			self.assertEqual(out["result"], "booked", out)
		return frappe.get_doc("Reservation", {"property": PROP, "ota_ref": ref})

	def cancel(self, res):
		(e,) = channex.revision_events({"id": "cxl-" + res.ota_ref, "status": "cancelled", "currency": self.currency,
		                                "ota_reservation_code": res.ota_ref, "ota_name": "Airbnb"})
		cm._apply_event(self.conn, e)
		return frappe.get_doc("Reservation", res.name)

	def with_resident_tax(self, res, before: float, check_out=None):
		"""The guest's document added a 10 % tax at the hotel (check-in)."""
		for row in res.night_rates:
			frappe.db.set_value("Reservation Night Rate", row.name, "gst_rate", 10)
		values = {"amount_before_tax": before, "tax_amount": round(before * 0.1, 2),
		          "amount_after_tax": round(before * 1.1, 2)}
		if check_out:
			values["check_out_date"] = check_out
		frappe.db.set_value("Reservation", res.name, values)
		return frappe.get_doc("Reservation", res.name)

	def shown(self, name):
		return cp.paid_at_booking_of([name]).get(name)

	def test_the_tax_added_at_the_hotel_is_not_paid_on_the_platform(self):
		res = self.with_resident_tax(self.book("ota", "bank_transfer", 10, nights=2, rate=525), 1050)
		self.assertEqual((float(res.amount_after_tax), res.ota_collect, res.status), (1155.0, cp.PLATFORM, "Confirmed"))
		self.assertEqual(self.shown(res.name), 1050.0)
		self.assertEqual(api.registration_card(res.name)["reservation"]["advance_paid"], 1050.0)
		self.assertEqual(self.shown(res.name), round(cp._platform_took(res), 2))

	def test_a_shortened_stay_shows_the_nights_left_without_the_tax(self):
		res = self.book("ota", "bank_transfer", 10, nights=3, rate=500)
		res = self.with_resident_tax(res, 1000, check_out=add_days(res.check_in_date, 2))
		self.assertEqual(float(res.amount_after_tax), 1100.0)
		self.assertEqual(self.shown(res.name), 1000.0)
		self.assertEqual(api.registration_card(res.name)["reservation"]["advance_paid"], 1000.0)

	def test_one_without_what_the_platform_sent_is_rebuilt_from_its_nights(self):
		res = self.book("ota", "bank_transfer", 10, nights=2, rate=525)
		res.db_set("ota_sent", None, update_modified=False)
		res = self.with_resident_tax(frappe.get_doc("Reservation", res.name), 1050)
		self.assertEqual(self.shown(res.name), 1050.0)

	def test_one_the_hotel_collects_shows_its_advance(self):
		res = self.book("property", "credit_card", 10)
		res.db_set("ota_collect", "Hotel", update_modified=False)  # Airbnb always collects its own
		api.record_advance(res.name, 100, "Cash", reference="UT pagado al reservar")
		self.assertEqual(self.shown(res.name), 100.0)
		self.assertEqual(api.registration_card(res.name)["reservation"]["advance_paid"], 100.0)
		# and one the platform collects but the hotel took money for: what the hotel took
		ota = self.book("ota", "bank_transfer", 12)
		# (taken while the hotel collected it: HR-496)
		ota.db_set("ota_collect", "Hotel", update_modified=False)
		api.record_advance(ota.name, 300, "Cash", reference="UT pagado al reservar")
		was = frappe.get_doc("Reservation", ota.name)
		frappe.db.set_value("Reservation", ota.name, "ota_collect", "OTA", update_modified=False)
		cp.collector_changed(frappe.get_doc("Reservation", ota.name), was)  # as saving it does
		self.assertEqual(self.shown(ota.name), 300.0)

	def test_a_cancelled_one_shows_its_advance(self):
		res = self.cancel(self.book("ota", "bank_transfer", 10))
		self.assertEqual(res.status, "Cancelled")
		self.assertEqual(self.shown(res.name), float(res.advance_paid or 0))

	def test_a_user_who_may_not_read_it_gets_nothing(self):
		res = self.book("ota", "bank_transfer", 10, nights=2, rate=525)
		user = ensure_user("ut.pagado.otro@test.local", ["Front Desk"])
		frappe.db.delete("User Permission", {"user": user, "allow": "Property"})
		frappe.get_doc({"doctype": "User Permission", "user": user, "allow": "Property",
		                "for_value": OTHER}).insert(ignore_permissions=True)
		frappe.clear_cache(user=user)
		frappe.set_user(user)  # nosemgrep: frappe-setuser -- the role under test
		try:
			self.assertEqual(cp.paid_at_booking_of([res.name]), {})
		finally:
			frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- back to the fixture user
		self.assertEqual(cp.paid_at_booking_of([res.name]), {res.name: 1050.0})

	def test_names_per_call_are_capped(self):
		with self.assertRaises(frappe.ValidationError):
			cp.paid_at_booking_of(["RES-X"] * (cp.PAID_AT_BOOKING_MAX + 1))
