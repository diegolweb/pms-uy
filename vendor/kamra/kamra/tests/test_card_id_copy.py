"""The registration card also lets the hotel copy the guest's ID document (86B). Whoever signed before it said so, or
online, never read that: their card keeps the text they signed under (`copy`).
A stay of two or more also lets it copy the ID of who stays with them (86E)."""

from __future__ import annotations

import json

import frappe
from frappe.utils import add_days, nowdate

from kamra.api import registration_card, update_occupants
from kamra.checkin import sign_registration_card
from kamra.tests.audit_fixtures import PROP_A, AuditTestCase, make_guest, make_property, make_reservation, make_room_type

SIGNATURE = "data:image/png;base64,AAAA"


class TestCardIdCopy(AuditTestCase):
	def setUp(self):
		super().setUp()
		make_property(PROP_A)
		self.res = make_reservation(PROP_A, make_room_type(PROP_A), nowdate(), add_days(nowdate(), 1), guest=make_guest()).name

	def card(self) -> tuple:
		out = registration_card(self.res)
		return bool(out["signature"]), out["signed_at_desk"], out["copy"]

	def party(self, adults: int, children: int, *names: str) -> None:
		frappe.db.set_value("Reservation", self.res, {"adults": adults, "children": children})
		update_occupants(self.res, [{"full_name": n} for n in names])

	def unsigned(self) -> None:
		frappe.db.set_value("Reservation", self.res, {"precheckin_signature": None, "checkin_steps": None})

	def test_only_who_signed_the_card_that_says_it_agreed(self):
		self.party(1, 0)
		self.assertEqual(self.card(), (False, False, 1))
		for people in (1, 2):
			self.unsigned()
			self.party(people, 0)
			frappe.db.set_value("Reservation", self.res, {"precheckin_signature": SIGNATURE, "precheckin_consent": 1})
			self.assertEqual(self.card(), (True, False, 0))  # online
			frappe.db.set_value("Reservation", self.res, "checkin_steps", json.dumps(
				{"registration_card": {"state": "done", "method": "screen", "at": "2026-12-27 15:00:00"}}))
			self.assertEqual(self.card(), (True, True, 0))  # at the desk, before
			# signed again: the card they were shown had that signature, and its text
			sign_registration_card(self.res, signature=SIGNATURE)
			self.assertEqual(self.card(), (True, True, 0))
			self.unsigned()
			for _again in range(2):
				sign_registration_card(self.res, signature=SIGNATURE)
				self.assertEqual(self.card(), (True, True, people))
			sign_registration_card(self.res, on_paper=1)  # the paper is the one that counts; the signature kept is not its own
			self.assertEqual(self.card(), (True, False, 0))

	def test_it_counts_who_the_booking_is_for_and_who_is_on_the_register(self):
		main = frappe.db.get_value("Reservation", self.res, "guest_name")
		for copy, party in ((1, (1, 0)), (1, (1, 0, main)), (2, (2, 0)), (2, (1, 1)), (2, (1, 0, "UT Mate")), (2, (1, 0, main, "UT Mate"))):
			with self.subTest(party):
				self.party(*party)
				self.assertEqual(self.card(), (False, False, copy))

	def test_a_signature_keeps_whose_id_it_was_for(self):
		self.party(1, 0)
		sign_registration_card(self.res, signature=SIGNATURE)
		self.party(2, 0, "UT Mate")  # joins later
		self.assertEqual(self.card(), (True, True, 1))
		sign_registration_card(self.res, signature=SIGNATURE)
		self.assertEqual(self.card(), (True, True, 1))
		self.unsigned()
		sign_registration_card(self.res, signature=SIGNATURE)
		self.party(1, 0)  # and leaves
		self.assertEqual(self.card(), (True, True, 2))
