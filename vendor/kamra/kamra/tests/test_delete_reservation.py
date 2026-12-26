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

from kamra import api, notifications, payments
from kamra.patches.v48 import record_current_payment_links
from kamra.reservation_state import expire_holds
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
from kamra.tests.test_payment_links_and_holds import LinkCase
from kamra.tests.test_public_booking_payment import PROP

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
			# closed with nothing on it: it took an invoice number all the same
			"invoiced bill": (lambda n: api.close_folio(self.folio(n)), "an invoice or a receipt"),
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
		# the done one first: finishing a clean closes the open ones of its room (71A)
		done_task = frappe.get_doc({"doctype": "Housekeeping Task", "property": PROP_A, "room": self.room,
		                            "reservation": name, "status": "Done"}).insert(ignore_permissions=True).name
		open_task = frappe.get_doc({"doctype": "Housekeeping Task", "property": PROP_A, "room": self.room,
		                            "reservation": name, "status": "Pending"}).insert(ignore_permissions=True).name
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

	def test_the_action_log_of_the_bill_and_the_tasks_does_not_hold_them(self):
		"""A link sent and annulled, or a task declined, leaves a line in the
		action log that names the bill or the task: the line stays, they go."""
		name = self.booking()
		folio = self.folio(name)
		self.link(name, "Replaced", -48)
		self.link(name, "Annulled", -24)
		log_action("send_payment_link", "Folio", folio, PROP_A, rationale="UT sent")
		clean = frappe.get_doc({"doctype": "Housekeeping Task", "property": PROP_A, "room": self.room,
		                        "reservation": name, "status": "Pending"}).insert(ignore_permissions=True).name
		log_action("hk_reject", "Housekeeping Task", clean, PROP_A, rationale="UT declined")
		# inspected, then sent back to clean
		inspection = frappe.get_doc({"doctype": "Housekeeping Task", "property": PROP_A, "room": self.room,
		                             "task_type": "Inspection", "clean_task": clean,
		                             "status": "Done"}).insert(ignore_permissions=True).name
		self.assertTrue(self.can_delete(name))

		self.assertEqual(api.delete_reservation(name), {"ok": True, "deleted": name})

		self.assertFalse(frappe.db.exists("Folio", folio))
		self.assertFalse(frappe.db.exists("Housekeeping Task", clean))
		self.assertEqual(frappe.db.get_value("Housekeeping Task", inspection, ["name", "clean_task"]),
		                 (inspection, None))
		for gone in (folio, clean):
			self.assertTrue(frappe.db.exists("Agent Action Log", {"reference_name": gone}))
		self.assertTrue(frappe.db.exists("Deleted Document", {"deleted_doctype": "Folio", "deleted_name": folio}))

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

	def test_the_night_audit_purges_only_the_waitlist_that_holds_nothing(self):
		"""The rule of the button: what holds something stays and the audit says so;
		the rest goes whole, no bill left behind naming a booking that is gone."""
		from kamra.folio import run_night_audit
		clean, paid, asked = (self.booking("Waitlist") for _ in range(3))
		empty_bill = api.split_folio(clean, "Extra")["folio"]
		dead = self.link(clean, "Annulled", -48)
		log_action("send_payment_link", "Folio", empty_bill, PROP_A, rationale="UT sent")
		bill = api.split_folio(paid, "Extra")["folio"]
		api.add_folio_payment(bill, "Cash", 500)
		live = self.link(asked, "Open", 24)
		for name in (clean, paid, asked):
			frappe.db.set_value("Reservation", name, {"check_in_date": d(-6), "check_out_date": d(-3)},
			                    update_modified=False)

		run_night_audit(PROP_A)

		self.assertFalse(frappe.db.exists("Reservation", clean))
		self.assertFalse(frappe.db.exists("Folio", {"reservation": clean}))
		self.assertFalse(frappe.db.exists("Payment Link Record", dead))
		for name in (paid, asked):
			self.assertTrue(frappe.db.exists("Reservation", name))
		self.assertTrue(frappe.db.exists("Folio Payment", {"parent": bill}))
		self.assertTrue(frappe.db.exists("Payment Link Record", live))
		log = frappe.get_all("Night Audit Run", filters={"property": PROP_A}, pluck="log")[0]
		self.assertIn("purged 1 stale waitlist entries", log)
		self.assertIn("kept 2 stale waitlist entries", log)
		self.assertIn(paid, log)
		self.assertIn(asked, log)


class TestDeleteAWebBooking(LinkCase):
	"""A booking of the web that nobody paid: the site made its link on its own."""

	def lapsed(self, dated: bool = False) -> str:
		"""Booked on the web, never paid, cancelled by its own hold. Not dated: from before
		Payment Link Record existed, its record made later by the patch, with no date."""
		if not dated:
			frappe.db.delete(payments.RECORD, {"link_id": "lh_1"})
		self.lapse()
		expire_holds()
		self.assertEqual(self.field("status"), "Cancelled")
		if not dated:
			record_current_payment_links.execute()
			self.assertEqual(self.record(), ("Open", None))
		return self.name

	def record(self):
		return frappe.db.get_value(payments.RECORD, {"link_id": "lh_1"}, ["state", "expires_at"])

	def can_delete(self) -> bool:
		return api.reservation_detail(self.name)["actions"]["can_delete"]

	def ends(self, status: str, hours: int, **more):
		self.live = {"status": status, "reference": None, "pending_since": None,
		             "expires_at": str(add_to_date(now_datetime(), hours=hours)), **more}

	def refused(self, why: str):
		with self.assertRaisesRegex(frappe.ValidationError, why):
			api.delete_reservation(self.name)
		self.assertTrue(frappe.db.exists("Reservation", self.name))
		self.assertTrue(frappe.db.exists(payments.RECORD, {"link_id": "lh_1"}))

	def test_never_paid_and_cancelled_on_its_own_goes_whole(self):
		folio = self.folio(self.lapsed())
		notifications.record(PROP, "front-desk", f"{self.name}: UT", doctype="Reservation", name=self.name)
		self.ends("expired", -200)
		self.assertTrue(self.can_delete())

		self.assertEqual(api.delete_reservation(self.name), {"ok": True, "deleted": self.name})

		self.assertFalse(frappe.db.exists("Reservation", self.name))
		self.assertFalse(frappe.db.exists("Folio", folio))
		self.assertFalse(frappe.db.exists(payments.RECORD, {"link_id": "lh_1"}))
		self.assertFalse(frappe.db.exists("Kamra Notification", {"reference_name": ("in", (self.name, folio))}))

	def test_a_link_with_no_date_is_asked_to_the_gateway_on_delete(self):
		self.lapsed()
		self.live = None
		self.assertTrue(self.can_delete())  # the drawer asks nothing
		self.refused("Could not check")
		self.ends("pending", -1, pending_since="2026-12-01T10:00:00Z")
		self.refused("Mercado Pago still has a payment")
		frappe.db.set_value(payments.RECORD, {"link_id": "lh_1"}, "expires_at", None)
		self.ends("paid", -1, reference="pay_ut")
		self.refused("Mercado Pago still has a payment")
		frappe.db.set_value(payments.RECORD, {"link_id": "lh_1"}, "expires_at", None)
		self.ends("pending", 3)
		self.refused("live payment link")
		self.assertIsNotNone(self.record()[1])  # kept: the drawer knows from now on
		self.assertFalse(self.can_delete())

	def test_the_list_of_links_keeps_the_date_the_gateway_gives(self):
		self.lapsed()
		self.ends("expired", -200)
		self.assertEqual(api.payment_links(reservation=self.name)[0]["status"], "expired")
		state, end = self.record()
		self.assertEqual(state, "Open")
		self.assertLess(end, now_datetime())
