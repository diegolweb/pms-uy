"""Security audit run 1: the anonymous booking engine (public_api)."""

from __future__ import annotations

from unittest.mock import patch

import frappe
from frappe.utils import add_days, nowdate

from kamra import public_api
from kamra.authz import hidden_blacklist_message
from kamra.tests.audit_fixtures import (
	AuditTestCase,
	make_guest,
	make_property,
	make_reservation,
	make_room,
	make_room_type,
)

PROP = "UT SecAudit Public"
# the per-IP rate limit is not under test
book = getattr(public_api.book, "__wrapped__", public_api.book)
submit = getattr(public_api.precheckin_submit, "__wrapped__", public_api.precheckin_submit)


class PublicBookingSecurityTestCase(AuditTestCase):
	properties = (PROP,)

	def setUp(self):
		super().setUp()
		frappe.local.lang = "en"
		make_property(PROP, booking_engine_enabled=1)
		self.rt = make_room_type(PROP, "STD", base_price=1000)
		make_room(PROP, self.rt, "101")

	def stay(self, day=30, **kw):
		return dict(property=PROP, room_type=self.rt, check_in_date=add_days(nowdate(), day),
		            check_out_date=add_days(nowdate(), day + 1), adults=1, **kw)

	def test_blacklisted_number_gets_the_hidden_refusal(self):
		make_guest("UT", last_name="Listed", phone="919800071001", blacklisted=1,
		           blacklist_reason="ut-secret-reason")
		with self.assertRaises(frappe.ValidationError) as cm:
			book(guest_name="Someone Else", phone="919800071001", **self.stay())
		self.assertNotIn("ut-secret-reason", str(cm.exception))
		self.assertNotIn("Listed", str(cm.exception))
		self.assertEqual(str(cm.exception), hidden_blacklist_message())

	def test_negative_children_are_refused(self):
		with self.assertRaises(frappe.ValidationError):
			book(guest_name="UT Neg", phone="919800071002", children=-10, **self.stay())
		with self.assertRaises(frappe.ValidationError):
			public_api.search_stay(PROP, add_days(nowdate(), 30), add_days(nowdate(), 31),
			                       adults=1, children=-10)

	def test_closed_or_disabled_property_takes_no_public_booking(self):
		for closed in ({"booking_engine_enabled": 0}, {"disabled": 1}):
			frappe.db.set_value("Property", PROP, {"booking_engine_enabled": 1, "disabled": 0, **closed})
			frappe.clear_document_cache("Property", PROP)
			with self.assertRaises(frappe.ValidationError):
				book(guest_name="UT Closed", phone="919800071003", **self.stay())
			with self.assertRaises(frappe.ValidationError):
				public_api.search_stay(PROP, add_days(nowdate(), 30), add_days(nowdate(), 31), adults=1)

	def test_reused_profile_keeps_its_email_and_consent(self):
		victim = make_guest("UT", last_name="Victim", phone="919800071004",
		                    email="victim@example.invalid")
		out = book(guest_name="UT Victim", phone="919800071004", email="other@example.invalid",
		           marketing_consent=1, **self.stay())
		# Hotel Roosevelt (HR-426, kamra_uy.booking.perfil): another email on the
		# same phone + name books under a NEW profile with that email, never the
		# existing one
		booked = frappe.db.get_value("Reservation", out["reservation"], "guest")
		self.assertNotEqual(booked, victim)
		self.assertEqual(frappe.db.get_value("Guest", booked, "email"), "other@example.invalid")
		g = frappe.db.get_value("Guest", victim, ["email", "marketing_consent"], as_dict=True)
		self.assertEqual((g.email, g.marketing_consent), ("victim@example.invalid", 0))
		# the profile's own email (any case) reuses it, still without consent on its behalf
		again = book(guest_name="UT Victim", phone="919800071004", email="Victim@Example.invalid",
		             marketing_consent=1, **self.stay(day=32))
		self.assertEqual(frappe.db.get_value("Reservation", again["reservation"], "guest"), victim)
		g = frappe.db.get_value("Guest", victim, ["email", "marketing_consent"], as_dict=True)
		self.assertEqual((g.email, g.marketing_consent), ("victim@example.invalid", 0))

	def test_identity_verified_on_another_stay_stays_locked(self):
		guest = make_guest("UT Verified", phone="919800071005", id_number="VERIFIED123")
		link = make_reservation(PROP, self.rt, add_days(nowdate(), 40), add_days(nowdate(), 41),
		                        guest=guest)
		verified = make_reservation(PROP, self.rt, add_days(nowdate(), 50), add_days(nowdate(), 51),
		                            guest=guest)
		frappe.db.set_value("Reservation", verified.name, "precheckin_status", "Verified")
		token = frappe.generate_hash(length=32)
		frappe.db.set_value("Reservation", link.name, "precheckin_token", token)
		with self.assertRaises(frappe.ValidationError):
			submit(token=token, id_type="Passport", id_number="CHANGED999")
		self.assertEqual(frappe.db.get_value("Guest", guest, "id_number"), "VERIFIED123")

	def test_in_house_only_the_desk_changes_the_identity(self):
		guest = make_guest("UT In House", phone="919800071006", id_type="Passport", id_number="OLD111",
		                   nationality="Indian")
		stays = [make_reservation(PROP, self.rt, add_days(nowdate(), day), add_days(nowdate(), day + 1), guest=guest)
		         for day in (60, 62)]
		tokens = [frappe.generate_hash(length=32) for _ in stays]
		for stay, token in zip(stays, tokens, strict=True):
			frappe.db.set_value("Reservation", stay.name, "precheckin_token", token)

		def identity():
			return frappe.db.get_value("Guest", guest, ["id_type", "id_number", "nationality"])

		# before arrival the link works as always
		self.assertFalse(public_api.precheckin_info(tokens[0])["guest"]["id_locked"])
		submit(token=tokens[0], id_type="Passport", id_number="NEW222", nationality="British")
		self.assertEqual(identity(), ("Passport", "NEW222", "British"))

		# in house, neither this stay's link nor the one of another booking of the same guest
		frappe.db.set_value("Reservation", stays[0].name, "status", "Checked In")
		for token in tokens:
			self.assertTrue(public_api.precheckin_info(token)["guest"]["id_locked"])
			for attempt in ({"id_type": "Passport", "id_number": "FAKE333"}, {"nationality": "Brazilian"}):
				with self.assertRaisesRegex(frappe.ValidationError, "ask at the desk"):
					submit(token=token, **attempt)
		# the rest, and the photo, still go in and leave the identity as it was
		with patch.object(public_api, "_save_id_image", return_value="/private/files/ut-id.jpg"):
			submit(token=tokens[0], city="Salto", id_image="data:image/png;base64,x")
		self.assertEqual(identity(), ("Passport", "NEW222", "British"))
		self.assertEqual(frappe.db.get_value("Guest", guest, ["city", "id_file"]), ("Salto", "/private/files/ut-id.jpg"))
