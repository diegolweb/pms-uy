"""The price preview of new dates and the room (70E): changing the dates of a
stay that keeps its room is refused before the price when the room is taken;
an early arrival is priced whatever its room, as it may go into another."""

from __future__ import annotations

import frappe

from kamra import api
from kamra.kamra.doctype.reservation.reservation import InventoryRefused
from kamra.tests.audit_fixtures import (
	PROP_A,
	TODAY,
	AuditTestCase,
	d,
	make_property,
	make_reservation,
	make_room,
	make_room_type,
)


class TestAmendPreviewRoom(AuditTestCase):
	properties = (PROP_A,)

	def setUp(self):
		super().setUp()
		self.at(TODAY, "kamra.folio", "kamra.business_date", "kamra.ledger", "kamra.checkin")
		make_property(PROP_A, business_date=TODAY)
		self.rt = make_room_type(PROP_A, "STD", base_price=1000)
		self.taken, self.free = (make_room(PROP_A, self.rt, n) for n in ("101", "102"))
		for room in (self.taken, self.free):
			frappe.db.set_value("Room", room, "housekeeping_status", "Clean")

	def preview(self, res, check_in, check_out, **kw):
		"""As the endpoint takes it."""
		return frappe.call(api.amend_stay_preview, reservation=res.name,
		                   check_in_date=check_in, check_out_date=check_out, **kw)

	def test_early_arrival_is_priced_with_its_room_still_taken(self):
		make_reservation(PROP_A, self.rt, d(-1), d(1), status="Checked In", room=self.taken)
		res = make_reservation(PROP_A, self.rt, d(1), d(3), room=self.taken)
		desk = self.preview(res, TODAY, d(3))  # the check-in screen's
		flagged = self.preview(res, TODAY, d(3), early_arrival=1)
		self.assertEqual(desk["new_amount"], flagged["new_amount"])
		self.assertGreater(desk["new_amount"], desk["current_amount"])
		api.check_in(res.name, room=self.free, early_arrival=1, confirm_price=1)
		after = frappe.db.get_value("Reservation", res.name, ["status", "room", "amount_after_tax"])
		self.assertEqual(after[:2], ("Checked In", self.free))
		self.assertAlmostEqual(float(after[2]), desk["new_amount"], places=2)

	def test_extending_into_a_taken_room_is_refused_before_the_price(self):
		res = make_reservation(PROP_A, self.rt, TODAY, d(2), status="Checked In", room=self.taken)
		make_reservation(PROP_A, self.rt, d(2), d(4), room=self.taken)
		with self.assertRaisesRegex(InventoryRefused, "Room 101 is already booked"):
			self.preview(res, TODAY, d(3), same_room=1)
		self.assertTrue(self.preview(res, TODAY, d(1), same_room=1)["needs_confirmation"])
