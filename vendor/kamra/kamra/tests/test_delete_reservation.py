"""Deleting a booking for real (api.delete_reservation).

Only a booking that was cancelled, waitlisted or never confirmed, that no
platform or group holds and that holds nothing anyone paid, owes or was
invoiced for. Its empty bill and dead payment links go with it, its
conversations stay in the inbox unlinked, the guest and the action log stay,
and Frappe keeps a copy in Deleted Document. Only who may delete a
Reservation (Hotel Admin, System Manager) - checked on the server - and only
by this way: not by the Desk nor Frappe's own API (Reservation.on_trash), but
for Administrator.
"""

from __future__ import annotations

from unittest.mock import patch

import frappe
from frappe.utils import add_to_date, now_datetime

from kamra import api
from kamra.savings import log_action
from kamra.tests.audit_fixtures import (
	PROP_A,
	TODAY,
	AuditTestCase,
	d,
	ensure_user,
	make_property,
	make_reservation,
	make_room,
	make_room_type,
)

DESK = "desk-delete-ut@example.com"
ADMIN = "admin-delete-ut@example.com"


class DeleteReservationTestCase(AuditTestCase):
	properties = (PROP_A,)

	def setUp(self):
		super().setUp()
		self.at(TODAY, "kamra.folio", "kamra.business_date", "kamra.ledger")
		make_property(PROP_A, business_date=TODAY)
		self.rt = make_room_type(PROP_A, "STD", base_price=1000)
		self.room = make_room(PROP_A, self.rt, "101")
		for number in range(102, 125):  # one booking per case, some left confirmed
			make_room(PROP_A, self.rt, str(number))

	def booking(self, status: str = "Cancelled"):
		res = make_reservation(PROP_A, self.rt, d(5), d(7), source="Website")
		if status != "Confirmed":
			frappe.db.set_value("Reservation", res.name, "status", status, update_modified=False)
		return res.name

	def folio(self, reservation: str) -> str:
		return frappe.db.get_value("Folio", {"reservation": reservation}) or frappe.get_doc({
			"doctype": "Folio", "property": PROP_A, "reservation": reservation, "folio_type": "Guest",
			"guest": frappe.db.get_value("Reservation", reservation, "guest")}).insert(
			ignore_permissions=True).name

	def link(self, reservation: str, state: str, expires_in_hours: float | None, **fields) -> str:
		return frappe.get_doc({
			"doctype": "Payment Link Record", "property": PROP_A, "folio": self.folio(reservation),
			"reservation": reservation, "link_id": frappe.generate_hash(length=10), "state": state,
			"expires_at": add_to_date(now_datetime(), hours=expires_in_hours) if expires_in_hours is not None
			else None, **fields}).insert(ignore_permissions=True).name

	def can_delete(self, reservation: str) -> bool:
		return api.reservation_detail(reservation)["actions"]["can_delete"]

	def test_what_cannot_be_deleted_stays(self):
		def paid(name):
			folio = self.folio(name)
			frappe.db.set_value("Reservation", name, "status", "Confirmed", update_modified=False)
			api.add_folio_payment(folio, "Cash", 500, kind="Advance")
			frappe.db.set_value("Reservation", name, "status", "Cancelled", update_modified=False)
			return folio

		def refunded(name):
			# paid and given back: the advance is 0 again, the rows stay on the bill
			folio = self.folio(name)
			frappe.db.set_value("Reservation", name, "status", "Confirmed", update_modified=False)
			api.add_folio_payment(folio, "Cash", 500, kind="Advance")
			api.refund_folio_payment(folio, 500, "Cash", "UT given back")
			frappe.db.set_value("Reservation", name, "status", "Cancelled", update_modified=False)
			self.assertEqual(frappe.db.get_value("Reservation", name, "advance_paid"), 0)
			return folio

		def fee(name):
			# only a cancellation fee on the bill, nothing paid
			folio = self.folio(name)
			frappe.db.set_value("Reservation", name, "status", "Confirmed", update_modified=False)
			api.add_folio_charge(folio, "Misc", "Cancellation fee (UT)", 300)
			frappe.db.set_value("Reservation", name, "status", "Cancelled", update_modified=False)
			self.assertFalse(frappe.db.exists("Folio Payment", {"parent": folio}))
			return folio

		def group(name):
			grp = frappe.get_doc({"doctype": "Group Booking", "property": PROP_A, "group_name": "UT group",
			                      "check_in_date": d(5), "check_out_date": d(7)}).insert(ignore_permissions=True)
			frappe.db.set_value("Reservation", name, "group_booking", grp.name, update_modified=False)
			return grp.name

		cases = {
			"Confirmed": (lambda n: frappe.db.set_value("Reservation", n, "status", "Confirmed"),
			              "Only cancelled, waitlisted"),
			"Checked In": (lambda n: frappe.db.set_value("Reservation", n, "status", "Checked In"),
			               "Only cancelled, waitlisted"),
			"Checked Out": (lambda n: frappe.db.set_value("Reservation", n, "status", "Checked Out"),
			                "Only cancelled, waitlisted"),
			"Pending Payment": (lambda n: frappe.db.set_value("Reservation", n, "status", "Pending Payment"),
			                    "Only cancelled, waitlisted"),
			"Requested": (lambda n: frappe.db.set_value("Reservation", n, "status", "Requested"),
			              "Only cancelled, waitlisted"),
			"platform": (lambda n: frappe.db.set_value("Reservation", n, {"ota_ref": "UT-OTA-491",
			                                                              "channel": "Booking.com"}),
			             "came from Booking.com"),
			"group": (group, "part of a group"),
			"payment on the bill": (paid, "payments or charges"),
			"paid and given back": (refunded, "payments or charges"),
			"cancellation fee only": (fee, "payments or charges"),
			"advance": (lambda n: frappe.db.set_value("Reservation", n, "advance_paid", 100), "payments or charges"),
			"security deposit": (lambda n: frappe.get_doc({
				"doctype": "Security Deposit", "reservation": n, "status": "Required", "required_amount": 100,
				"property": PROP_A}).insert(ignore_permissions=True).name, "payments or charges"),
			"open link": (lambda n: self.link(n, "Open", 24), "live payment link"),
			"open link with no expiry": (lambda n: self.link(n, "Open", None), "live payment link"),
			"paid link": (lambda n: self.link(n, "Paid", -24), "live payment link"),
			"late payment": (lambda n: self.link(n, "Annulled", -24, late_payment=1), "live payment link"),
			# a kind this rule does not know keeps the booking too
			"another record": (lambda n: frappe.get_doc({
				"doctype": "Service Ticket", "property": PROP_A, "subject": "Extra towels",
				"category": "Housekeeping", "reservation": n}).insert(ignore_permissions=True).name,
			                   "linked to it"),
		}
		for case, (make, why) in cases.items():
			with self.subTest(case):
				name = self.booking()
				kept = make(name)
				self.assertFalse(self.can_delete(name))
				with self.assertRaisesRegex(frappe.ValidationError, why):
					api.delete_reservation(name)
				self.assertTrue(frappe.db.exists("Reservation", name))
				if case in ("payment on the bill", "paid and given back"):
					self.assertTrue(frappe.db.exists("Folio", kept))
					self.assertTrue(frappe.db.exists("Folio Payment", {"parent": kept}))
				if case == "cancellation fee only":
					self.assertTrue(frappe.db.exists("Folio Charge", {"parent": kept}))

	def test_the_gateway_with_a_payment_on_its_way_keeps_it(self):
		name = self.booking()
		self.link(name, "Open", -24)  # lapsed: the gateway is asked
		self.assertTrue(self.can_delete(name))  # the drawer never asks it
		with patch("kamra.payments.unsettled_payment", return_value={"state": "pending", "since": None}), \
				self.assertRaisesRegex(frappe.ValidationError, "Mercado Pago still has a payment"):
			api.delete_reservation(name)
		self.assertTrue(frappe.db.exists("Reservation", name))

	def test_a_deletable_booking_goes_whole_and_the_guest_stays(self):
		name = self.booking()
		guest = frappe.db.get_value("Reservation", name, "guest")
		folio = self.folio(name)
		dead = [self.link(name, "Annulled", -48), self.link(name, "Open", -24)]
		message = frappe.get_doc({"doctype": "WhatsApp Message", "property": PROP_A, "direction": "Inbound",
		                          "guest": guest, "reservation": name}).insert(ignore_permissions=True).name
		chat = frappe.get_doc({"doctype": "Assistant Conversation", "property": PROP_A, "channel": "whatsapp",
		                       "conversation": "59899000491", "reservation": name}).insert(
			ignore_permissions=True).name
		open_task = frappe.get_doc({"doctype": "Housekeeping Task", "property": PROP_A, "room": self.room,
		                            "reservation": name, "status": "Pending"}).insert(ignore_permissions=True).name
		done_task = frappe.get_doc({"doctype": "Housekeeping Task", "property": PROP_A, "room": self.room,
		                            "reservation": name, "status": "Done"}).insert(ignore_permissions=True).name
		log_action("cancel_reservation", "Reservation", name, PROP_A, rationale="UT cancelled")
		self.assertTrue(self.can_delete(name))

		self.assertEqual(api.delete_reservation(name), {"ok": True, "deleted": name})

		self.assertFalse(frappe.db.exists("Reservation", name))
		self.assertFalse(frappe.db.exists("Folio", folio))
		self.assertFalse(frappe.db.exists("Payment Link Record", {"name": ("in", dead)}))
		self.assertFalse(frappe.db.exists("Housekeeping Task", open_task))
		self.assertTrue(frappe.db.exists("Guest", guest))
		self.assertEqual(frappe.db.get_value("WhatsApp Message", message, "reservation"), None)
		self.assertEqual(frappe.db.get_value("Assistant Conversation", chat, "reservation"), None)
		self.assertEqual(frappe.db.get_value("Housekeeping Task", done_task, "reservation"), None)
		self.assertTrue(frappe.db.exists("Agent Action Log", {"action_type": "cancel_reservation",
		                                                      "reference_name": name}))
		self.assertTrue(frappe.db.exists("Deleted Document", {"deleted_doctype": "Reservation",
		                                                      "deleted_name": name}))
		# the number is not given again
		self.assertNotEqual(self.booking(), name)

	def test_the_front_desk_cannot_even_through_the_api(self):
		name = self.booking()
		self.assertTrue(self.can_delete(name))
		frappe.set_user(ensure_user(DESK, ["Front Desk"]))
		try:
			self.assertFalse(self.can_delete(name))
			with self.assertRaises(frappe.PermissionError):
				api.delete_reservation(name)
		finally:
			frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- test fixture
		self.assertTrue(frappe.db.exists("Reservation", name))

	def test_a_hotel_admin_deletes_only_with_the_button(self):
		"""Not by the Desk nor Frappe's own API, which skip these rules (D-HR-159):
		DELETE /api/resource and the Desk's form both end in frappe.delete_doc."""
		import frappe.client
		gone, kept = self.booking(), self.booking()
		frappe.set_user(ensure_user(ADMIN, ["Hotel Admin"]))
		try:
			self.assertTrue(frappe.has_permission("Reservation", "delete", doc=kept))
			for delete in (lambda: frappe.client.delete("Reservation", kept),
			               lambda: frappe.delete_doc("Reservation", kept),
			               lambda: frappe.delete_doc("Reservation", kept, force=True)):
				with self.assertRaises(frappe.PermissionError):
					delete()
			self.assertTrue(self.can_delete(gone))
			self.assertEqual(api.delete_reservation(gone), {"ok": True, "deleted": gone})
		finally:
			frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- test fixture
		self.assertTrue(frappe.db.exists("Reservation", kept))
		self.assertFalse(frappe.db.exists("Reservation", gone))
		frappe.delete_doc("Reservation", kept, force=True)  # Administrator still can
		self.assertFalse(frappe.db.exists("Reservation", kept))

	def test_the_night_audit_still_purges_stale_waitlist_entries(self):
		from kamra.kamra.doctype.reservation.reservation import delete_for_good
		name = self.booking("Waitlist")
		frappe.set_user(ensure_user(ADMIN, ["Hotel Admin"]))
		try:
			delete_for_good(name)
		finally:
			frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- test fixture
		self.assertFalse(frappe.db.exists("Reservation", name))
