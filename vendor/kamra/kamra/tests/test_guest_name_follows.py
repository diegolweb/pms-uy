"""HR-472: a guest renamed at the desk shows the new name on their open and
future bookings, bills, itineraries, tickets and laundry, without saving any of
them (no money, availability or channel hook runs and `modified` stays); the
closed ones keep the name they were billed under. The patch aligns the ones a
rename left behind before this, and does nothing the second time."""

from unittest.mock import patch

import frappe
from frappe.model.document import Document
from frappe.tests import IntegrationTestCase
from frappe.utils import add_days, nowdate

from kamra.api import create_booking
from kamra.patches.v48 import align_guest_names_on_open_stays

COPIES = ("Reservation", "Folio", "Itinerary", "Service Ticket", "Laundry Order")


class GuestNameFollowsTestCase(IntegrationTestCase):
	def setUp(self):
		frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- test fixture
		frappe.local.lang = "en"
		self.property = frappe.get_doc({"doctype": "Property",
			"property_name": "TEST GUEST NAME " + frappe.generate_hash(length=8),
			"country": "Uganda", "currency": "UGX"}).insert(ignore_permissions=True).name
		room_type = frappe.get_doc({"doctype": "Room Type", "property": self.property,
			"room_type_code": "STD", "room_type_name": "Standard", "base_price": 1000,
			"adults_capacity": 2}).insert(ignore_permissions=True).name
		for n in ("101", "102"):
			frappe.get_doc({"doctype": "Room", "property": self.property,
				"room_type": room_type, "room_number": n}).insert(ignore_permissions=True)
		stays = [create_booking(self.property, room_type, str(add_days(nowdate(), a)),
		                        str(add_days(nowdate(), a + 2)), "Karin Sosa",
		                        phone="+256 700 000 472")["reservation"] for a in (10, 20)]
		self.guest = frappe.db.get_value("Reservation", stays[0], "guest")
		self.assertEqual(frappe.db.get_value("Reservation", stays[1], "guest"), self.guest)
		# the first stay is ahead; the second is made into one that already left
		self.open = self._paperwork(stays[0], "Open", "In Progress", "Requested")
		self.closed = self._paperwork(stays[1], "Closed", "Closed", "Delivered")
		frappe.db.set_value("Reservation", stays[1], "status", "Checked Out", update_modified=False)
		self.stamps = {(dt, n): frappe.db.get_value(dt, n, "modified")
		               for docs in (self.open, self.closed) for dt, n in docs.items()}

	def tearDown(self):
		frappe.db.rollback()

	def _paperwork(self, reservation: str, folio: str, ticket: str, laundry: str) -> dict:
		docs = {"Reservation": reservation}
		docs["Folio"] = frappe.db.get_value("Folio", {"reservation": reservation}) or frappe.get_doc({
			"doctype": "Folio", "property": self.property, "reservation": reservation,
			"guest": self.guest}).insert(ignore_permissions=True).name
		docs["Itinerary"] = frappe.get_doc({"doctype": "Itinerary", "guest": self.guest}).insert(
			ignore_permissions=True).name
		frappe.db.set_value("Reservation", reservation, "itinerary", docs["Itinerary"], update_modified=False)
		docs["Service Ticket"] = frappe.get_doc({"doctype": "Service Ticket", "property": self.property,
			"subject": "Extra towels", "category": "Housekeeping", "reservation": reservation,
			"guest": self.guest}).insert(ignore_permissions=True).name
		docs["Laundry Order"] = frappe.get_doc({"doctype": "Laundry Order", "property": self.property,
			"order_type": "Guest", "reservation": reservation,
			"room": frappe.db.get_value("Room", {"property": self.property})}).insert(ignore_permissions=True).name
		frappe.db.set_value("Folio", docs["Folio"], "status", folio, update_modified=False)
		frappe.db.set_value("Service Ticket", docs["Service Ticket"], "status", ticket, update_modified=False)
		frappe.db.set_value("Laundry Order", docs["Laundry Order"], "status", laundry, update_modified=False)
		return docs

	def _names(self, docs: dict) -> dict:
		return {dt: frappe.db.get_value(dt, n, "guest_name") for dt, n in docs.items()}

	def test_a_new_name_reaches_the_open_ones_only_without_saving_them(self):
		self.assertEqual(self._names(self.open), dict.fromkeys(COPIES, "Karin Sosa"))
		saved, real = [], Document.run_method

		def spy(doc, method, *args, **kwargs):
			saved.append(doc.doctype)
			return real(doc, method, *args, **kwargs)

		guest = frappe.get_doc("Guest", self.guest)
		guest.first_name, guest.last_name = "Paulo", "Sosa"
		with patch.object(Document, "run_method", spy):
			guest.save(ignore_permissions=True)
		self.assertEqual(self._names(self.open), dict.fromkeys(COPIES, "Paulo Sosa"))
		self.assertEqual(self._names(self.closed), dict.fromkeys(COPIES, "Karin Sosa"))
		self.assertFalse(set(saved) & set(COPIES), saved)
		self.assertEqual({k: frappe.db.get_value(*k, "modified") for k in self.stamps}, self.stamps)

	def test_the_patch_aligns_what_an_earlier_rename_left_behind(self):
		# the profile was renamed before the name followed: only the guest changed
		frappe.db.set_value("Guest", self.guest, {"first_name": "Paulo", "full_name": "Paulo Sosa"},
		                    update_modified=False)
		align_guest_names_on_open_stays.execute()
		self.assertEqual(self._names(self.open), dict.fromkeys(COPIES, "Paulo Sosa"))
		self.assertEqual(self._names(self.closed), dict.fromkeys(COPIES, "Karin Sosa"))
		self.assertEqual({k: frappe.db.get_value(*k, "modified") for k in self.stamps}, self.stamps)
		from kamra.kamra.doctype.guest.guest import align_copied_names
		self.assertEqual(align_copied_names(), {})
