"""Folio payment and security-deposit collects are idempotent (#550)."""

from __future__ import annotations

import frappe

from kamra import api, cashier
from kamra.folio import void_charge as void_folio_charge
from kamra.tests.audit_fixtures import (
	PROP_A, TODAY, AuditTestCase, d, guest_folio, make_property, make_reservation,
	make_room, make_room_type,
)


class TestPaymentIdempotency(AuditTestCase):
	properties = (PROP_A,)

	def setUp(self):
		super().setUp()
		self.at(TODAY, "kamra.folio", "kamra.business_date", "kamra.ledger")
		make_property(PROP_A, business_date=TODAY, security_deposit_amount=500,
		              require_cashier_pin=0)
		self.rt = make_room_type(PROP_A, "PID", base_price=1000)
		self.room = make_room(PROP_A, self.rt, "PID101")
		self.res = make_reservation(
			PROP_A, self.rt, d(-1), d(2), status="Checked In", room=self.room)
		self.folio = guest_folio(self.res.name)
		cashier.open_session(PROP_A, 500)

	def _payment_count(self, folio: str) -> int:
		return len(frappe.get_doc("Folio", folio).payments)

	def test_add_folio_payment_key_replays(self):
		first = api.add_folio_payment(
			self.folio, "Cash", 100, kind="Payment",
			idempotency_key="ut-pay-k1")
		again = api.add_folio_payment(
			self.folio, "Cash", 100, kind="Payment",
			idempotency_key="ut-pay-k1")
		self.assertEqual(again.get("idempotent_replay"), 1)
		self.assertEqual(self._payment_count(self.folio), 1)
		self.assertAlmostEqual(
			float(frappe.db.get_value("Folio", self.folio, "balance")),
			float(first["balance"]), places=2)
		# a new key posts a second payment
		api.add_folio_payment(
			self.folio, "Cash", 50, kind="Payment",
			idempotency_key="ut-pay-k2")
		self.assertEqual(self._payment_count(self.folio), 2)

	def test_a_key_with_another_payment_is_refused_not_taken_as_there(self):
		"""A key that comes back with another amount or mode is not that payment: nobody is told it is there."""
		def post(amount, mode="Cash", **k):
			return api.add_folio_payment(self.folio, mode, amount, idempotency_key="ut-other-k1", **k)

		post(100)
		for amount, mode in ((60, "Cash"), (100, "UPI")):
			with self.assertRaisesRegex(frappe.ValidationError, "100.* was already recorded here"):
				post(amount, mode)
		self.assertEqual(post(100).get("idempotent_replay"), 1)
		self.assertEqual(self._payment_count(self.folio), 1)

		row = {"folio": self.folio, "mode": "Cash", "amount": 30, "idempotency_key": "ut-other-k2"}
		self.assertNotIn("idempotent_replay", api.add_folio_payments([row]))
		self.assertEqual(api.add_folio_payments([row])["idempotent_replay"], 1)

		coming = make_reservation(PROP_A, self.rt, d(5), d(7), status="Confirmed").name
		for take in (api.record_advance, api.collect_security_deposit):
			key = f"ut-other-{take.__name__}"
			take(coming, 40, "Cash", idempotency_key=key)
			self.assertEqual(take(coming, 40, "Cash", idempotency_key=key).get("idempotent_replay"), 1)
			with self.assertRaisesRegex(frappe.ValidationError, "already recorded here"):
				take(coming, 41, "Cash", idempotency_key=key)
		self.assertEqual(self._payment_count(guest_folio(coming)), 2)

	def test_a_foreign_payment_asked_again_is_the_same(self):
		"""Notes go on the bill as "Foreign Cash" and in the hotel's money: asked again as they were given, a replay."""
		from kamra import ledger
		ledger.upsert_exchange_rate(PROP_A, "USD", 80, 80)
		def post(amount, currency="USD"):
			return api.add_folio_payment(self.folio, "Cash", amount, currency=currency, idempotency_key="ut-fx-k1")

		post(10)
		self.assertEqual(post(10).get("idempotent_replay"), 1)
		for amount, currency in ((11, "USD"), (800, None), (10, None)):
			with self.assertRaisesRegex(frappe.ValidationError, "USD 10.00 .*already recorded here"):
				post(amount, currency)
		self.assertEqual(self._payment_count(self.folio), 1)

	def test_charge_key_replays(self):
		"""The desk's charge whose answer was lost is asked again with its key: one line, and the guest owes it once."""
		def lines():
			return [c for c in frappe.get_doc("Folio", self.folio).charges if c.description == "UT Taxi"]

		first = api.add_folio_charge(self.folio, "Misc", "UT Taxi", 100, idempotency_key="ut-charge-k1")
		again = api.add_folio_charge(self.folio, "Misc", "UT Taxi", 100, idempotency_key="ut-charge-k1")
		self.assertEqual((again.get("idempotent_replay"), len(lines())), (1, 1))
		self.assertAlmostEqual(float(again["balance"]), float(first["balance"]), places=2)

		first = api.post_stay_charge(self.res.name, "Misc", "UT Taxi", 100, idempotency_key="ut-charge-k2")
		again = api.post_stay_charge(self.res.name, "Misc", "UT Taxi", 100, idempotency_key="ut-charge-k2")
		self.assertEqual((again.get("idempotent_replay"), again["folio"], len(lines())), (1, first["folio"], 2))
		self.assertAlmostEqual(float(again["balance"]), float(first["balance"]), places=2)
		# another charge, the same in everything: another key, another line
		api.add_folio_charge(self.folio, "Misc", "UT Taxi", 100, idempotency_key="ut-charge-k3")
		self.assertEqual(len(lines()), 3)

	def test_charge_key_of_a_voided_line_charges_again(self):
		"""Posted, voided and asked for again with the key it had: the void took it off, so it goes on the bill."""
		def owed():
			return float(frappe.db.get_value("Folio", self.folio, "balance"))

		api.add_folio_charge(self.folio, "Misc", "UT Taxi", 100, idempotency_key="ut-void-k1")
		charged = owed()
		row = next(c.name for c in frappe.get_doc("Folio", self.folio).charges if c.idempotency_key == "ut-void-k1")
		# the desk's screens know a charge they see by its key (forgetShown)
		for bill in (api.folio_invoice(self.folio)["folio"], api.get_folio(self.res.name)):
			self.assertIn("ut-void-k1", [c.get("idempotency_key") for c in bill["charges"]])
		void_folio_charge(self.folio, row, "wrong room")
		again = api.add_folio_charge(self.folio, "Misc", "UT Taxi", 100, idempotency_key="ut-void-k1")
		self.assertFalse(again.get("idempotent_replay"))
		self.assertAlmostEqual(owed(), charged, places=2)
		# and that one stands: once more is a replay
		self.assertEqual(api.add_folio_charge(
			self.folio, "Misc", "UT Taxi", 100, idempotency_key="ut-void-k1").get("idempotent_replay"), 1)

	def test_charge_key_is_of_its_own_bill(self):
		"""The same key on another bill of the stay is another charge, not "already there"."""
		extra = api.split_folio(self.res.name)["folio"]
		api.add_folio_charge(self.folio, "Misc", "UT Taxi", 100, idempotency_key="ut-bill-k1")
		other = api.add_folio_charge(extra, "Misc", "UT Taxi", 100, idempotency_key="ut-bill-k1")
		self.assertFalse(other.get("idempotent_replay"))
		self.assertEqual(frappe.db.count("Folio Charge", {"parent": extra, "description": "UT Taxi"}), 1)

	def test_charge_key_replays_where_the_main_room_pays(self):
		"""A group's room whose charges go on the main room's bill: asked again with its key, one line."""
		for number in ("PID102", "PID103"):
			make_room(PROP_A, self.rt, number)
		made = api.create_group_booking(
			property=PROP_A, group_name="UT Group", check_in_date=d(0), check_out_date=d(2),
			rooms=[{"room_type": self.rt, "count": 2}], guest_name="UT Group")
		main, room = [r if isinstance(r, str) else r["reservation"] for r in made["created"]]
		frappe.db.set_value("Group Booking", made["group_booking"], {
			"master_reservation": main, "master_pays": "Everything except liquor"})
		first = api.post_stay_charge(room, "Misc", "UT Taxi", 100, idempotency_key="ut-group-k1")
		self.assertNotEqual(frappe.db.get_value("Folio", first["folio"], "reservation"), room)
		again = api.post_stay_charge(room, "Misc", "UT Taxi", 100, idempotency_key="ut-group-k1")
		self.assertEqual((again.get("idempotent_replay"), again["folio"]), (1, first["folio"]))
		self.assertEqual(frappe.db.count("Folio Charge", {"description": "UT Taxi"}), 1)

	def test_collect_security_deposit_key_replays(self):
		if not frappe.db.exists("DocType", "Security Deposit"):
			self.skipTest("Security Deposit doctype not installed")
		one = api.collect_security_deposit(
			self.res.name, 200, mode="Cash",
			idempotency_key="ut-dep-k1")
		two = api.collect_security_deposit(
			self.res.name, 200, mode="Cash",
			idempotency_key="ut-dep-k1")
		self.assertEqual(two.get("idempotent_replay"), 1)
		self.assertAlmostEqual(float(one["collected"]), float(two["collected"]))
		# only one Security Deposit payment on the folio
		kinds = [p.payment_kind for p in frappe.get_doc("Folio", self.folio).payments]
		self.assertEqual(kinds.count("Security Deposit"), 1)
		# a new press posts again
		api.collect_security_deposit(
			self.res.name, 100, mode="Cash",
			idempotency_key="ut-dep-k2")
		kinds = [p.payment_kind for p in frappe.get_doc("Folio", self.folio).payments]
		self.assertEqual(kinds.count("Security Deposit"), 2)
