# One live payment link per folio (Payment Link Record): a new link replaces
# the open one on the gateway first, and is never sent over one the gateway
# says was paid.

from itertools import count
from unittest.mock import patch

import frappe

from frappe.utils import CallbackManager

from kamra import localization, payments
from kamra.tests.test_public_booking_payment import WebDepositCase


class TestNewLinkReplacesTheOpenOne(WebDepositCase):
	def setUp(self):
		super().setUp()
		self.gateway(test_mode=0, key_id="ut_key", key_secret="ut-not-a-secret")
		ids = count(1)

		def made(*a, **k):
			n = next(ids)
			return f"plr_{n}", f"https://pay.example.test/plr_{n}"

		# the booking page may send its own deposit link first: either way the
		# folio ends with one open link, the one asked for here
		with patch.object(localization, "create_gateway_link", side_effect=made), \
				patch.object(localization, "gateway_cancels_links", return_value=False):
			self.folio_name = self.folio(self.book()["reservation"])
			self.first = payments.create_payment_link(self.folio_name, amount=10)["link_id"]
		self.cancels = patch.object(localization, "gateway_cancels_links", return_value=True)
		self.cancels.start()
		self.addCleanup(self.cancels.stop)

	def state(self, link_id):
		return frappe.db.get_value(payments.RECORD, {"link_id": link_id}, "state")

	def test_a_new_link_replaces_the_open_one_on_the_gateway(self):
		self.assertEqual(self.state(self.first), "Open")
		with patch.object(localization, "cancel_gateway_link", return_value={}) as cancelled, \
				patch.object(localization, "create_gateway_link",
				             return_value=("plr_new", "https://pay.example.test/plr_new")):
			payments.create_payment_link(self.folio_name, amount=25)
		self.assertEqual([c.args[2] for c in cancelled.call_args_list], [self.first])
		self.assertEqual(self.state(self.first), "Replaced")
		self.assertEqual(self.state("plr_new"), "Open")
		self.assertEqual(frappe.db.get_value("Folio", self.folio_name, "payment_link_id"), "plr_new")
		self.assertEqual(frappe.get_all(payments.RECORD, {"folio": self.folio_name, "state": "Open"},
		                                pluck="link_id"), ["plr_new"])

	def test_nothing_is_sent_over_a_link_the_gateway_says_was_paid(self):
		with patch.object(frappe.local.db, "after_rollback", CallbackManager()), \
				patch.object(localization, "cancel_gateway_link",
		                  side_effect=payments.LinkAlreadyPaid("paid")), \
				patch.object(localization, "create_gateway_link",
				             return_value=("plr_new", "https://pay.example.test/plr_new")) as made:
			with self.assertRaises(payments.LinkAlreadyPaid):
				payments.create_payment_link(self.folio_name, amount=25)
		made.assert_not_called()
		self.assertEqual(self.state(self.first), "Paid")  # what the gateway says (the next try creates)
		self.assertIsNone(frappe.db.get_value(payments.RECORD, {"link_id": "plr_new"}))
		self.assertEqual(frappe.db.get_value("Folio", self.folio_name, "payment_link_id"), self.first)
		self.assertEqual(frappe.db.get_value("Folio", self.folio_name, "payment_link_amount"), 10)

	def test_a_paid_link_whose_payment_is_on_the_folio_does_not_stop_the_new_one(self):
		# paid and posted before its record existed, and left Open by the v48 patch
		payments.settle_payment_link(self.folio_name, self.first, 10, reference="pay_1")
		frappe.db.set_value(payments.RECORD, {"link_id": self.first}, "state", "Open")
		with patch.object(frappe.local.db, "after_rollback", CallbackManager()), \
				patch.object(localization, "cancel_gateway_link",
				             side_effect=payments.LinkAlreadyPaid("paid")), \
				patch.object(localization, "gateway_link_status",
				             return_value={"status": "paid", "reference": "pay_1"}), \
				patch.object(localization, "create_gateway_link",
				             return_value=("plr_new", "https://pay.example.test/plr_new")):
			payments.create_payment_link(self.folio_name, amount=25)
		self.assertEqual(self.state(self.first), "Paid")
		self.assertEqual(frappe.get_all(payments.RECORD, {"folio": self.folio_name, "state": "Open"},
		                                pluck="link_id"), ["plr_new"])

	def test_a_link_the_gateway_says_was_paid_is_paid_and_the_next_try_creates(self):
		# a record left Open by the v48 patch for a link core already reports paid
		# (core was restarting): the refusal marks it Paid, and that survives the
		# request's rollback, so the folio can take a new link
		queued = CallbackManager()
		with patch.object(frappe.local.db, "after_rollback", queued), \
				patch.object(localization, "cancel_gateway_link",
				             side_effect=payments.LinkAlreadyPaid("paid")), \
				patch.object(localization, "create_gateway_link",
				             return_value=("plr_new", "https://pay.example.test/plr_new")) as made:
			with self.assertRaises(payments.LinkAlreadyPaid):
				payments.create_payment_link(self.folio_name, amount=25)
			made.assert_not_called()
			self.assertEqual(self.state(self.first), "Paid")
			# the rollback undoes the write; its callback writes it again, for good
			frappe.db.set_value(payments.RECORD, {"link_id": self.first}, "state", "Open")
			with patch.object(frappe.local.db, "commit") as committed:
				queued.run()
			committed.assert_called_once()
			self.assertEqual(self.state(self.first), "Paid")
			payments.create_payment_link(self.folio_name, amount=25)
		self.assertEqual(self.state("plr_new"), "Open")
		self.assertEqual(frappe.db.get_value("Folio", self.folio_name, "payment_link_id"), "plr_new")
