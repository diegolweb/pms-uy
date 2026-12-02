"""What the guest-messages assistant may know (HR-393): only Approved entries
with an answer reach it, approving needs approve_knowledge (enforced by the
controller, not only the API), the limits hold, an answer that came from a
guest conversation cannot carry that guest's data, and erasing the guest
takes their proposals. Names, numbers and bookings are invented."""

from unittest.mock import patch

import frappe
from frappe.permissions import add_permission, update_permission_property
from frappe.tests import IntegrationTestCase
from frappe.utils import add_days, nowdate

from kamra import assistant_conversations as ac
from kamra import assistant_knowledge as ak

ADMIN = "ak.admin@test.local"
DESK = "ak.desk@test.local"
PHONE = "+598 99 765 431"


def _user(email: str, *roles: str) -> str:
	if not frappe.db.exists("User", email):
		frappe.get_doc({
			"doctype": "User", "email": email, "first_name": email.split("@")[0],
			"enabled": 1, "user_type": "System User", "send_welcome_email": 0,
			"roles": [{"role": r} for r in roles],
		}).insert(ignore_permissions=True)
	frappe.clear_cache(user=email)
	return email


class AssistantKnowledgeTestCase(IntegrationTestCase):
	def setUp(self):
		frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- test fixture setup
		frappe.local.lang = "en"
		self.property = self.make_property()
		_user(ADMIN, "Hotel Admin")
		_user(DESK, "Front Desk")

	def tearDown(self):
		frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- test fixture teardown
		frappe.db.rollback()
		frappe.clear_cache(doctype=ak.DT)
		for u in (ADMIN, DESK):
			frappe.clear_cache(user=u)

	# --- fixtures ---------------------------------------------------------------

	def make_property(self) -> str:
		return frappe.get_doc({"doctype": "Property",
			"property_name": "TEST AK " + frappe.generate_hash(length=8),
			"country": "Uruguay", "currency": "USD"}).insert(ignore_permissions=True).name

	def entry(self, question="¿Hay cochera?", answer="Sí, sin cargo.", status="Proposed",
	          property=None, **kw) -> str:
		return frappe.get_doc({"doctype": ak.DT, "property": property or self.property,
		                       "question": question, "answer": answer, "status": status,
		                       **kw}).insert(ignore_permissions=True).name

	def as_user(self, user: str):
		frappe.set_user(user)  # nosemgrep: frappe-setuser -- the role under test

	def status(self, name: str) -> str:
		return frappe.db.get_value(ak.DT, name, "status")

	def guest_conversation(self) -> tuple[str, str, str]:
		"""An invented guest with a booking and a WhatsApp conversation."""
		room_type = frappe.get_doc({"doctype": "Room Type", "property": self.property,
			"room_type_code": "STD", "room_type_name": "Standard", "base_price": 100,
			"adults_capacity": 2}).insert(ignore_permissions=True).name
		guest = frappe.get_doc({"doctype": "Guest", "first_name": "Prueba",
		                        "last_name": "Apellidoficticio", "phone": PHONE,
		                        "email": "prueba.ficticia@example.com",
		                        "id_number": "4.123.987-2"}).insert(ignore_permissions=True).name
		res = frappe.get_doc({"doctype": "Reservation", "property": self.property,
			"room_type": room_type, "guest": guest, "status": "Confirmed",
			"check_in_date": add_days(nowdate(), 10), "check_out_date": add_days(nowdate(), 13),
			"adults": 2}).insert(ignore_permissions=True).name
		conv = frappe.get_doc({"doctype": ac.DT, "property": self.property, "channel": "whatsapp",
		                       "conversation": "+59899765431", "reservation": res,
		                       "guest": guest}).insert(ignore_permissions=True).name
		return guest, res, conv

	# --- (1) nothing unapproved reaches the assistant ---------------------------

	def test_only_approved_entries_with_an_answer_reach_the_assistant(self):
		first = self.entry("¿Hay cochera?", "Sí, sin cargo.", status="Approved")
		self.entry("¿Aceptan mascotas?", "No.", status="Proposed")
		self.entry("¿Hay gimnasio?", "No.", status="Discarded")
		empty = self.entry("¿A qué hora es el desayuno?", "")
		second = self.entry("Estacionamiento", "En la calle.", status="Approved")
		self.assertEqual(ak.approved_text(self.property),
		                 "## ¿Hay cochera?\nSí, sin cargo.\n\n## Estacionamiento\nEn la calle.")
		self.assertTrue(frappe.db.get_value(ak.DT, first, "approved_by"))
		with self.assertRaises(frappe.ValidationError):
			ak.set_status(self.property, [empty], "Approved")
		self.assertEqual(self.status(empty), "Proposed")
		self.assertEqual(self.status(second), "Approved")

	# --- (2) who approves --------------------------------------------------------

	def test_the_desk_cannot_see_or_edit_the_list(self):
		self.entry()
		self.as_user(DESK)
		with self.assertRaises(frappe.PermissionError):
			ak.entries(self.property)
		with self.assertRaises(frappe.PermissionError):
			ak.save(self.property, "¿Hay cochera?", "Sí.")

	def test_hotel_admin_approves_and_another_propertys_entry_is_not_found(self):
		name = self.entry()
		other = self.entry(property=self.make_property())
		self.as_user(ADMIN)
		listed = ak.entries(self.property)
		self.assertTrue(listed["can_approve"])
		self.assertEqual([e["name"] for e in listed["entries"]], [name])
		self.assertNotIn("conversation", listed["entries"][0])
		self.assertEqual(ak.set_status(self.property, [name], "Approved"), {"updated": 1})
		self.assertEqual(frappe.db.get_value(ak.DT, name, "approved_by"), ADMIN)
		with self.assertRaises(frappe.DoesNotExistError):
			ak.set_status(self.property, f'["{other}"]', "Approved")
		with self.assertRaises(frappe.DoesNotExistError):
			ak.save(self.property, "Otra", "Otra.", name=other)
		self.assertEqual(self.status(other), "Proposed")

	def test_write_without_approve_knowledge_saves_but_never_approves(self):
		approved = self.entry("Estacionamiento", "En la calle.", status="Approved")
		# the hotel took approve_knowledge away from Hotel Admin in Role Permission Manager
		add_permission(ak.DT, "Hotel Admin", 0)
		update_permission_property(ak.DT, "Hotel Admin", 0, "approve_knowledge", 0)
		frappe.clear_cache(doctype=ak.DT)
		self.as_user(ADMIN)
		self.assertFalse(ak.entries(self.property)["can_approve"])
		mine = ak.save(self.property, "¿Hay cochera?", "Sí.")["name"]
		self.assertEqual(self.status(mine), "Proposed")
		with self.assertRaises(frappe.PermissionError):
			ak.set_status(self.property, [mine], "Approved")
		doc = frappe.get_doc(ak.DT, mine)
		doc.status = "Approved"
		with self.assertRaises(frappe.PermissionError):
			doc.save()
		self.assertEqual(self.status(mine), "Proposed")
		# editing an approved text sends it back to pending
		ak.save(self.property, "Estacionamiento", "En la calle, gratis.", name=approved)
		self.assertEqual(self.status(approved), "Proposed")
		self.assertIsNone(frappe.db.get_value(ak.DT, approved, "approved_by"))

	def test_a_staff_answer_is_born_proposed(self):
		name = self.entry(status="Approved", source="Staff answer")
		self.assertEqual(self.status(name), "Proposed")

	# --- (3) limits ---------------------------------------------------------------

	def test_the_limits(self):
		with self.assertRaises(frappe.ValidationError):
			self.entry(answer="x" * (ak.MAX_ANSWER + 1))
		with self.assertRaises(frappe.ValidationError):
			self.entry(question="x" * (ak.MAX_QUESTION + 1))
		for i in range(14):
			self.entry(f"Tema {i}", "y" * 4000, status="Approved")  # ~56,400 characters
		big = self.entry("Tema grande", "z" * 4000)
		small = self.entry("Tema chico", "Corto.")
		before = ak.approved_text(self.property)
		with self.assertRaises(frappe.ValidationError):
			ak.set_status(self.property, [small, big], "Approved")
		self.assertEqual((self.status(small), self.status(big)), ("Proposed", "Proposed"))
		self.assertEqual(ak.approved_text(self.property), before)

	# --- (4) the guest's data -------------------------------------------------------

	def test_an_answer_with_the_guests_data_cannot_be_approved(self):
		_guest, res, conv = self.guest_conversation()
		for answer in ("Se lo confirmamos a Apellidoficticio en el momento.",
		               "Llamen al 099 765 431 y se lo resolvemos.",
		               f"Como en la reserva {res}, la cochera es sin cargo.",
		               "Escriban a prueba.ficticia@example.com."):
			name = self.entry("¿Hay cochera?", answer, conversation=conv, source="Staff answer")
			with self.assertRaises(frappe.ValidationError) as caught:
				ak.set_status(self.property, [name], "Approved")
			self.assertNotIn("Apellidoficticio", str(caught.exception))
			self.assertNotIn("765", str(caught.exception))
			self.assertEqual(self.status(name), "Proposed")
		clean = self.entry("¿Hay cochera?", "Sí, sin cargo, a 50 metros.", conversation=conv,
		                   source="Staff answer")
		ak.set_status(self.property, [clean], "Approved")
		self.assertEqual(self.status(clean), "Approved")

	# --- (5) erasing the guest ------------------------------------------------------

	def test_erasing_the_guest_takes_their_proposals_and_unlinks_the_approved(self):
		from kamra import privacy
		guest, _res, conv = self.guest_conversation()
		proposed = self.entry("¿Hay cochera?", "Sí.", conversation=conv, source="Staff answer")
		approved = self.entry("Estacionamiento", "En la calle.", conversation=conv,
		                      source="Staff answer")
		ak.set_status(self.property, [approved], "Approved")
		# the edit leaves the text before it in Version (track_changes): it goes with the guest
		# (frappe skips versions under tests unless asked)
		doc = frappe.get_doc(ak.DT, approved)
		doc.answer = "En la calle, sin cargo."
		doc.save(ignore_version=False)
		versions = {"ref_doctype": ak.DT, "docname": ("in", [proposed, approved])}
		self.assertTrue(frappe.db.exists("Version", versions))
		privacy.erase_guest(guest)
		self.assertFalse(frappe.db.exists("Version", versions))
		self.assertFalse(frappe.db.exists(ak.DT, proposed))
		status, conversation = frappe.db.get_value(ak.DT, approved, ["status", "conversation"])
		self.assertEqual(status, "Approved")
		self.assertFalse(conversation)

	def test_the_erasure_is_logged_even_if_the_clean_up_fails(self):
		from kamra import privacy
		guest, _res, conv = self.guest_conversation()
		proposed = self.entry("¿Hay cochera?", "Sí.", conversation=conv, source="Staff answer")
		with patch.object(ak, "_forget_guest", side_effect=RuntimeError("boom")):
			privacy.erase_guest(guest)
		self.assertTrue(frappe.db.exists("Agent Action Log", {
			"action_type": "erase_guest", "reference_doctype": "Guest", "reference_name": guest}))
		self.assertTrue(frappe.db.exists(ak.DT, proposed))
		log = frappe.get_all("Error Log", filters={"method": "Assistant Knowledge: erase clean-up failed"},
		                     fields=["error"], order_by="creation desc", limit=1)
		self.assertTrue(log)
		self.assertNotIn("Apellidoficticio", log[0].error)
