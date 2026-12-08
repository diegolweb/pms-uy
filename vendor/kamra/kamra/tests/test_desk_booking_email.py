"""The guest's email typed on a desk booking (HR-435) is on their profile
before the stay is saved: the payment link and the confirmation go there. The
desk's replaces another one, blank changes nothing, an agent's only fills an
empty one, and a mistyped one is refused before anything is made."""

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import add_days, nowdate

from kamra import api


class DeskBookingEmailTestCase(IntegrationTestCase):
	def setUp(self):
		frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- test fixture
		frappe.local.lang = "en"
		self.property = frappe.get_doc({"doctype": "Property",
			"property_name": "TEST DESK MAIL " + frappe.generate_hash(length=8),
			"country": "Uganda", "currency": "UGX"}).insert(ignore_permissions=True).name
		self.room_type = frappe.get_doc({"doctype": "Room Type", "property": self.property,
			"room_type_code": "STD", "room_type_name": "Standard", "base_price": 1000,
			"adults_capacity": 2}).insert(ignore_permissions=True).name
		self.rooms = [frappe.get_doc({"doctype": "Room", "property": self.property,
			"room_type": self.room_type, "room_number": str(101 + n),
			"housekeeping_status": "Clean"}).insert(ignore_permissions=True).name for n in range(9)]
		self.tag = frappe.generate_hash(length=6)

	def mail(self, who: str) -> str:
		return f"{who}-{self.tag}@example.com"

	def profile(self, name: str, email: str | None = None, **fields) -> str:
		return frappe.get_doc({"doctype": "Guest", "first_name": name, "last_name": self.tag,
			"email": email, **fields}).insert(ignore_permissions=True).name

	def book(self, name: str = "Desk", **kw) -> str:
		"""The guest the booking went under."""
		return api.create_booking(self.property, self.room_type, nowdate(), str(add_days(nowdate(), 1)),
		                          f"{name} {self.tag}", **kw)["guest"]

	def email_of(self, guest: str) -> str:
		return frappe.db.get_value("Guest", guest, "email") or ""

	def test_the_desks_email_is_on_the_profile_and_blank_leaves_it(self):
		new = self.book("New", email=f"  {self.mail('new')} ")
		self.assertEqual(self.email_of(new), self.mail("new"))

		picked = self.profile("Picked")
		self.assertEqual(self.book("Picked", guest=picked, email=self.mail("first")), picked)
		self.assertEqual(self.email_of(picked), self.mail("first"))  # it had none
		self.book("Picked", guest=picked, email=self.mail("typed"))
		self.assertEqual(self.email_of(picked), self.mail("typed"))  # the desk's wins
		for blank in (None, "", "  "):
			self.book("Picked", guest=picked, email=blank)
			self.assertEqual(self.email_of(picked), self.mail("typed"))

		# the profile matched by phone and name
		known = self.profile("Known", self.mail("old"), phone="+256700435001")
		self.assertEqual(self.book("Known", phone="+256 700 435 001", email=self.mail("known")), known)
		self.assertEqual(self.email_of(known), self.mail("known"))

	def test_an_agent_fills_an_empty_email_and_never_changes_one(self):
		empty, kept = self.profile("Empty"), self.profile("Kept", self.mail("kept"))
		self.book("Empty", guest=empty, email=self.mail("agent"), source="AI Agent")
		self.book("Kept", guest=kept, email=self.mail("agent"), source="AI Agent")
		self.assertEqual((self.email_of(empty), self.email_of(kept)), (self.mail("agent"), self.mail("kept")))
		frappe.flags.kamra_agent_call = "MCP"
		try:
			self.book("Kept", guest=kept, email=self.mail("agent"), idempotency_key=f"mcp-{self.tag}")
		finally:
			frappe.flags.kamra_agent_call = None
		self.assertEqual(self.email_of(kept), self.mail("kept"))

	def test_a_mistyped_email_is_refused_before_anything_is_made(self):
		guests = frappe.db.count("Guest")
		days = (nowdate(), str(add_days(nowdate(), 1)))
		for bad in ("ana@", "ana@example", "ana example@example.com", "a@example.com, b@example.com"):
			with self.subTest(bad=bad):
				with self.assertRaisesRegex(frappe.ValidationError, "valid email"):
					self.book(email=bad)
				with self.assertRaisesRegex(frappe.ValidationError, "valid email"):
					api.walk_in(self.property, self.room_type, self.rooms[0], days[1], "Desk", email=bad)
				with self.assertRaisesRegex(frappe.ValidationError, "valid email"):
					api.create_group_booking(self.property, "Desk group", *days,
					                         [{"room_type": self.room_type}], "Desk", email=bad)
		self.assertEqual(frappe.db.count("Guest"), guests)
		self.assertFalse(frappe.db.exists("Group Booking", {"property": self.property}))
		self.assertFalse(frappe.db.exists("Reservation", {"property": self.property}))

	def test_a_walk_in_and_a_group_keep_it_too_but_not_for_another_named_guest(self):
		days = (nowdate(), str(add_days(nowdate(), 1)))
		out = api.walk_in(self.property, self.room_type, self.rooms[0], days[1], f"Walker {self.tag}",
		                  email=self.mail("walker"), defer_check_in=1)
		self.assertEqual(self.email_of(frappe.db.get_value("Reservation", out["reservation"], "guest")),
		                 self.mail("walker"))

		out = api.create_group_booking(
			self.property, "Desk group", *days,
			[{"room_type": self.room_type}, {"room_type": self.room_type, "guest_name": f"Other {self.tag}"}],
			f"Contact {self.tag}", phone="+256700435002", email=self.mail("contact"))
		self.assertEqual(out["skipped"], [])
		contact, other = (frappe.db.get_value("Reservation", r, "guest") for r in out["created"])
		self.assertEqual((self.email_of(contact), self.email_of(other)), (self.mail("contact"), ""))
