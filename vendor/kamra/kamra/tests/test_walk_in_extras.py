"""A walk-in saves the party the desk was quoted for: the extra guests agreed
above the room's capacity (and their charge) and the pets."""

from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import add_days, flt, nowdate

from kamra import api


class TestWalkInExtras(IntegrationTestCase):
	def setUp(self):
		frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- test fixture
		frappe.local.lang = "en"
		self.tomorrow = str(add_days(nowdate(), 1))
		self.prop = frappe.get_doc({"doctype": "Property",
			"property_name": "TEST WALK " + frappe.generate_hash(length=8),
			"pets_allowed": 1, "pet_charge": 300,
			"pet_charge_basis": "Per night"}).insert(ignore_permissions=True).name
		self.rt = frappe.get_doc({"doctype": "Room Type", "property": self.prop,
			"room_type_code": "TWN", "room_type_name": "Twin", "base_price": 4000,
			"tax_percent": 10, "adults_capacity": 2, "max_extra_beds": 1}
		).insert(ignore_permissions=True).name
		self.room = frappe.get_doc({"doctype": "Room", "property": self.prop,
			"room_type": self.rt, "room_number": "101",
			"housekeeping_status": "Clean"}).insert(ignore_permissions=True).name

	def quote(self, **party):
		return api.get_quote(self.prop, self.rt, nowdate(), self.tomorrow, adults=2, **party)

	def walk_in(self, **party):
		return api.walk_in(self.prop, self.rt, self.room, self.tomorrow, "Walk In Guest",
		                   adults=2, defer_check_in=1, **party)

	def test_the_extra_guest_and_its_charge_are_booked(self):
		quote = self.quote(over_capacity_charge=800)
		self.assertGreater(quote["amount_after_tax"], self.quote()["amount_after_tax"])
		out = self.walk_in(over_capacity_guests=1, over_capacity_charge=800,
		                   over_capacity_reason="Extra bed agreed at the desk")
		res = frappe.get_doc("Reservation", out["reservation"])
		self.assertEqual((res.over_capacity_guests, flt(res.over_capacity_charge)), (1, 800))
		self.assertEqual(res.over_capacity_reason, "Extra bed agreed at the desk")
		self.assertAlmostEqual(flt(res.amount_after_tax), quote["amount_after_tax"], delta=0.01)
		self.assertAlmostEqual(flt(out["amount_after_tax"]), quote["amount_after_tax"], delta=0.01)

	def test_pets_are_booked(self):
		quote = self.quote(pets=1)
		self.assertGreater(quote["amount_after_tax"], self.quote()["amount_after_tax"])
		out = self.walk_in(pets=1)
		res = frappe.get_doc("Reservation", out["reservation"])
		self.assertEqual(res.pets, 1)
		self.assertAlmostEqual(flt(res.amount_after_tax), quote["amount_after_tax"], delta=0.01)

	def test_an_exempt_stay_is_saved_exempt(self):
		frappe.db.set_value("Property", self.prop, "room_levy_percent", 10)
		frappe.clear_document_cache("Property", self.prop)
		exempt = self.quote(levy_exempt=1)["amount_after_tax"]
		self.assertLess(exempt, self.quote()["amount_after_tax"])
		res = frappe.get_doc("Reservation", self.walk_in(levy_exempt=1)["reservation"])
		self.assertEqual(res.levy_exempt, 1)
		self.assertAlmostEqual(flt(res.amount_after_tax), exempt, delta=0.01)

	def test_asked_again_it_is_one_arrival_with_its_money_and_another_payment_is_refused(self):
		"""The answer was lost: the same key books and collects once, says what it collected, and never answers
		"already there" for another amount or mode."""
		frappe.db.set_value("Property", self.prop, "require_cashier_pin", 0)
		def arrive(amount, mode="Cash", key="ut-walk-k1", **k):
			return self.walk_in(payment_amount=amount, payment_mode=mode if amount else None, idempotency_key=key, **k)
		def rows():
			return frappe.get_all("Folio Payment", filters={"parenttype": "Folio", "parent": first["folio"]}, fields=["amount", "mode"])

		with patch("kamra.cashier.require_open_session", return_value=None):
			first = arrive(100)
			again = arrive(100)
			self.assertEqual({k: again[k] for k in first}, first)
			self.assertEqual(again["idempotent_replay"], 1)
			for amount, mode in ((60, "Cash"), (100, "UPI"), (0, None)):
				with self.assertRaisesRegex(frappe.ValidationError, f"{first['reservation']}.*Collected: .*100.*Cash"):
					arrive(amount, mode)
			self.assertEqual([(flt(r.amount), r.mode) for r in rows()], [(100, "Cash")])
		self.assertEqual(frappe.db.count("Reservation", {"property": self.prop}), 1)

	def test_a_card_payment_keeps_its_network_and_last_digits(self):
		frappe.db.set_value("Property", self.prop, "require_cashier_pin", 0)
		with patch("kamra.cashier.require_open_session", return_value=None):
			out = self.walk_in(payment_amount=100, payment_mode="Card", payment_card_network="Visa", payment_card_last4="4242")
		self.assertEqual(
			frappe.get_all("Folio Payment", filters={"parenttype": "Folio", "parent": out["folio"]},
			               fields=["mode", "card_network", "card_last4"]),
			[{"mode": "Card", "card_network": "Visa", "card_last4": "4242"}])

	def test_an_arrival_with_nothing_collected_does_not_take_a_payment_in_silence(self):
		first = self.walk_in(idempotency_key="ut-walk-k2")
		with patch("kamra.cashier.require_open_session", return_value=None), self.assertRaisesRegex(frappe.ValidationError, "Collected: "):
			self.walk_in(payment_amount=100, payment_mode="Cash", idempotency_key="ut-walk-k2")
		self.assertEqual(self.walk_in(idempotency_key="ut-walk-k2")["reservation"], first["reservation"])

	def test_at_another_total_than_the_one_shown_nothing_is_booked_nor_collected(self):
		frappe.db.set_value("Room Type", self.rt, "tax_percent", 0)
		frappe.clear_document_cache("Room Type", self.rt)
		shown = self.quote()["amount_after_tax"]
		frappe.db.set_value("Room Type", self.rt, "base_price", 4500)
		frappe.clear_document_cache("Room Type", self.rt)
		pay = {"payment_mode": "Cash", "payment_amount": shown}
		held = frappe.db.count("Folio Payment")
		frappe.db.savepoint("request")
		self.assertRaises(api.PriceConfirmationRequired, self.walk_in, expected_total=shown, **pay)
		frappe.db.rollback(save_point="request")
		self.assertFalse(frappe.db.exists("Reservation", {"property": self.prop}))
		self.assertEqual(frappe.db.count("Folio Payment"), held)
		now = self.quote()["amount_after_tax"]
		self.assertGreater(now, shown)
		out = self.walk_in(expected_total=now, **pay)
		self.assertEqual((out["amount_after_tax"], out["paid"]), (now, shown))
