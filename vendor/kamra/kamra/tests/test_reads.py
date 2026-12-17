# Copyright (c) 2026, HeyKoala and contributors
# For license information, please see license.txt

"""Opening a booking or its check-out sheet while somebody else saves (kamra.reads): what it posts to work the bill out
takes no number from the counter everybody shares, a figure lost to another request is worked out again, and nothing that
had written something is ever repeated. Against the real database, with a second connection, as in test_lost_race."""

from types import SimpleNamespace
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from kamra import api, checkout
from kamra.folio import open_folio
from kamra.lost_race import ATTEMPTS
from kamra.reads import reading, undo_everything
from kamra.tests.audit_fixtures import AuditTestCase, d, make_property, make_reservation, make_room, make_room_type
from kamra.tests.test_lost_race import BUMP
from kamra.tests.test_savings_lost_transaction import _second_connection

ROW = "HR509READ-"
PROP = "UT HR509 Reads"


class TestALostRead(IntegrationTestCase):
	def setUp(self):
		super().setUp()
		self.other = _second_connection()
		self.addCleanup(self.other.close)
		self.addCleanup(frappe.db.rollback)
		self.other.sql(BUMP, (ROW,))
		self.other.commit()
		frappe.db.rollback()
		self.runs, self.losing = 0, 1

	def lose(self, *_args):
		"""A row changed by another request after this one began to read, the first `losing` times."""
		self.runs += 1
		frappe.db.sql("SELECT `current` FROM `tabSeries` WHERE `name` = %s", (ROW,))  # the snapshot
		if self.runs <= self.losing:
			self.other.sql(BUMP, (ROW,))
			self.other.commit()
		frappe.db.sql("SELECT `current` FROM `tabSeries` WHERE `name` = %s FOR UPDATE", (ROW,))
		return {"the": "bill"}

	def write(self) -> None:
		frappe.db.sql("INSERT INTO `tabSeries` (`name`, `current`) VALUES (%s, 1)", (f"{ROW}{frappe.generate_hash(length=8)}",))

	def project(self):
		self.runs = 0
		with patch("kamra.folio.post_remaining_nights", side_effect=self.lose), \
				patch.object(api, "_guest_folio_sums", return_value={"X": "figure"}):
			return api._checkout_projection(["X"], docs={"X": SimpleNamespace(flags={})})

	def test_the_bill_is_worked_out_again_and_costs_the_figure_at_worst(self):
		with reading():
			self.assertEqual((self.project(), self.runs), ({"X": "figure"}, 2))
			self.losing = 99
			self.assertEqual((self.project(), self.runs), ({}, ATTEMPTS))

	def test_a_request_that_had_written_is_never_repeated(self):
		for reads in (True, False):  # whatever it says of itself
			with self.subTest(reads=reads), reading(reads):
				frappe.db.rollback()
				self.write()
				with self.assertRaises(frappe.QueryDeadlockError):
					self.project()
				self.assertEqual(self.runs, 1)

	def test_what_was_written_still_counts_after_a_trial_is_undone(self):
		# Frappe forgets every write when it goes back to a savepoint: the next figure lost would take them along
		with reading():
			self.write()
			with checkout._NoTrace("ut_undone"):
				self.write()
			with self.assertRaises(frappe.QueryDeadlockError):
				self.project()
			self.assertEqual(self.runs, 1)
			frappe.db.rollback()
			self.write()
			self.losing = 0
			self.project()
			self.assertFalse(undo_everything())
			# and what was undone does not count: a request that kept nothing may still be worked out again
			frappe.db.rollback()
			with checkout._NoTrace("ut_undone"):
				self.write()
			self.assertTrue(undo_everything())

	def test_the_check_out_sheet_too(self):
		with patch.object(checkout, "_checkout_context", side_effect=self.lose):
			self.assertEqual((checkout.checkout_context("X"), self.runs), ({"the": "bill"}, 2))
			frappe.db.rollback()
			self.runs = 0
			self.write()
			with self.assertRaises(frappe.QueryDeadlockError):
				checkout.checkout_context("X")
			self.assertEqual(self.runs, 1)
			self.runs, self.losing = 0, 99
			frappe.db.rollback()
			with self.assertRaisesRegex(frappe.ValidationError, "being updated"):  # no figure, and no server error
				checkout.checkout_context("X")


class TestATrialTakesNoNumber(AuditTestCase):
	properties = (PROP,)

	def test_working_the_bill_out_takes_no_number(self):
		make_property(PROP, business_date=d(0))
		room_type = make_room_type(PROP, "H509")
		company = frappe.get_doc({
			"doctype": "Corporate Account", "company_name": "UT HR509 Co", "credit_allowed": 1,
			"billing_rules": [{"charge_type": "Room", "pay_by": "Company"}]}).insert(ignore_permissions=True).name
		res = make_reservation(PROP, room_type, d(0), d(2), status="Checked In",
		                       room=make_room(PROP, room_type, "509"), company=company)

		with patch("frappe.model.naming.getseries", side_effect=AssertionError("asked for the next number")):
			self.assertGreater(api._stay_balance(res.name).get("covered", 0), 0)  # its company's bill was opened to say it
			self.assertIn("Company", [f["folio_type"] for f in checkout.checkout_context(res.name)["folios"]])
		self.assertFalse(frappe.db.exists("Folio", {"reservation": res.name, "folio_type": "Company"}))
		# and the real one takes the next, as always
		make_room(PROP, room_type, "510")
		real = make_reservation(PROP, room_type, d(0), d(1))
		self.assertRegex(open_folio(real), r"^FOLIO-\d{4}-\d{5}$")
