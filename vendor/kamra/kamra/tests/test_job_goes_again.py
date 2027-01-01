# Copyright (c) 2026, HeyKoala and contributors
# For license information, please see license.txt

"""A job of the queue that the database drops is made again (kamra.lost_race.job_goes_again): the link it was annulling
ends annulled, once, and is told once. Nobody picks up these jobs later, so one that was lost left the link to be paid."""

from unittest.mock import patch

import frappe
from frappe.utils import CallbackManager, add_to_date, now_datetime

from kamra import erpnext_bridge, payments
from kamra.lost_race import LOST, after_job
from kamra.tests.test_payment_links_and_holds import LinkCase


def queue_runs(method, lost_at, error=frappe.QueryDeadlockError, **kwargs):
	"""`method` as the queue runs it, and again as Frappe does (background_jobs.execute_job): the first time it gets to
	`lost_at`, the database drops what it did. What its last go gives."""
	losses, real, had = [error("lost")], frappe.get_attr(lost_at), getattr(frappe.local, "job", None)

	def loses(*a, **kw):
		if losses:
			raise losses.pop()
		return real(*a, **kw)

	frappe.db.savepoint("ut_queue")
	try:
		with patch(lost_at, loses):
			for _go in range(2):
				frappe.local.job = frappe._dict(method=method)
				undone = CallbackManager()
				try:
					with patch.object(frappe.local.db, "after_rollback", undone):
						return frappe.get_attr(method)(**kwargs)
				except frappe.RetryBackgroundJobError:
					frappe.db.rollback(save_point="ut_queue")
					with patch.object(frappe.local.db, "commit"):
						undone.run()
					frappe.flags.kamra_job_goes_again = None  # Frappe starts the next go anew
					frappe.local.document_cache = {}
		raise AssertionError(f"{method} was lost again")
	finally:
		frappe.local.job = had


class TestAJobTheDatabaseDropsIsMadeAgain(LinkCase):
	WRITTEN = "kamra.realtime.notify"  # the link annulled and the booking told: all of it is lost
	ANNULLING = "kamra.assistant_changes.on_link_annulled"  # in the middle of it, where any error is "could not be annulled"

	def setUp(self):
		super().setUp()
		self.bill = self.folio(self.name)
		self.later = str(add_to_date(now_datetime(), minutes=1))

	def told(self):
		return frappe.get_all("Comment", filters={"reference_name": self.name, "content": ("like", "%link of%")}, pluck="content")

	def test_a_link_is_annulled_once_and_told_once(self):
		for job, kwargs in (("close_links_paid_another_way", {"since": self.later}), ("close_links_over", {})):
			for lost_at in (self.WRITTEN, self.ANNULLING):
				for error in LOST:
					with self.subTest(job=job, lost_at=lost_at, error=error.__name__), \
							patch.object(payments, "most_a_link_may_charge", return_value=1.0):
						frappe.db.savepoint("ut_job")
						self.cancelled.clear()
						before, bells = len(self.told()), self.bells()
						self.assertEqual(queue_runs(f"kamra.payments.{job}", lost_at, error, folio=self.bill, **kwargs), ["lh_1"])
						self.assertEqual((self.link_state(), len(self.told()) - before, self.bells() - bells), ("Annulled", 1, 0))
						self.assertIn("annulled", self.told()[0])
						# asked again there: annulled twice, it stands as after the first time (cancel_gateway_link)
						self.assertEqual(self.cancelled, ["lh_1"] * 2)
						frappe.db.rollback(save_point="ut_job")
						frappe.local.document_cache = {}

	def test_one_that_was_already_paid_still_rings_the_desk_once(self):
		self.live = {"status": "paid", "reference": "pay_late", "pending_since": None}
		bells = self.bells()
		queue_runs("kamra.payments.close_links_paid_another_way", self.WRITTEN, folio=self.bill, since=self.later)
		self.assertEqual((self.link_state(), self.bells() - bells, len(self.told())), ("Paid", 1, 1))

	def test_a_link_the_gateway_no_longer_charges_ends_annulled_here(self):
		name = frappe.db.get_value(payments.RECORD, {"link_id": "lh_1"}, "name")
		queue_runs("kamra.payments.keep_annulled", self.ANNULLING, name=name, state="Annulled", keep_hold=True,
		           outdated=False, by="Guest")
		self.assertEqual(frappe.db.get_value(payments.RECORD, name, ["state", "annulled_by"]), ("Annulled", "Guest"))

	def test_the_day_goes_to_the_books(self):
		with patch.object(erpnext_bridge, "_closed_date", return_value="2026-01-01") as asked, \
				patch.object(erpnext_bridge, "erpnext_installed", return_value=True), \
				patch.object(erpnext_bridge, "_day_rows", return_value=[]):
			queue_runs("kamra.erpnext_bridge.after_night_audit", "kamra.erpnext_bridge.journal_lines", property=self.properties[0],
			           business_date="2026-01-01")
		self.assertEqual(asked.call_count, 2)

	def test_asked_from_a_screen_the_error_is_the_one_it_was(self):
		for job in (None, frappe._dict(method="kamra.link_watch.run")):  # or from inside another job
			had = getattr(frappe.local, "job", None)
			frappe.local.job = job
			frappe.db.savepoint("ut_screen")
			try:
				with patch(self.WRITTEN, side_effect=frappe.QueryDeadlockError("lost")), \
						self.assertRaises(frappe.QueryDeadlockError):
					payments.close_links_paid_another_way(self.bill, self.later)
			finally:
				frappe.db.rollback(save_point="ut_screen")
				frappe.local.job = had

	def test_one_made_again_ends_as_done(self):
		"""Frappe reads frappe.local.job once more at the end, and the last go took it: it raised, with the work saved."""
		self.assertIn("kamra.lost_race.after_job", frappe.get_hooks("after_job"))
		had = getattr(frappe.local, "job", None)
		try:
			frappe.local.job = None
			after_job(method="x", kwargs={}, result=None)
			frappe.local.job.after_job.run()
			frappe.local.job = mine = frappe._dict(after_job=CallbackManager())
			after_job(method="x", kwargs={}, result=None)
			self.assertIs(frappe.local.job, mine)
		finally:
			frappe.local.job = had
