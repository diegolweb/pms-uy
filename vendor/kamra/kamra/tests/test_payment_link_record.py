# One live payment link per folio (Payment Link Record): a new link replaces
# the open one on the gateway first, and is never sent over one the gateway
# says was paid.

from itertools import count
from unittest.mock import patch

import frappe

from frappe.utils import CallbackManager

from kamra import api, localization, payments
from kamra.lost_race import NOTHING_SAVED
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

	def asked(self, cmd, lost_at, error, **kwargs):
		"""The desk asks for `cmd`, and the database drops it at `lost_at`, once. The gateway's calls, in order."""
		calls, losses, undo = [], [error("lost")], frappe.db.rollback
		real = frappe.get_attr(lost_at)

		def loses(*a, **k):
			if losses:
				raise losses.pop()
			return real(*a, **k)

		gateway = frappe._dict(
			cancel_link=lambda settings, link_id: calls.append(f"cancel {link_id}") or {},
			create_link=lambda settings, **k: calls.append("create") or ("plr_new", "https://pay.example.test/plr_new"))
		self.addCleanup(setattr, frappe.local, "form_dict", frappe.local.form_dict)
		self.addCleanup(setattr, frappe.local, "request", getattr(frappe.local, "request", None))
		frappe.local.request = frappe._dict(path=f"/api/method/kamra.api.{cmd}")
		frappe.local.form_dict = frappe._dict(cmd=f"kamra.api.{cmd}")
		frappe.db.savepoint("ut_asked")
		try:
			with patch.object(localization, "_provider", return_value=gateway), patch(lost_at, loses), \
					patch.object(frappe.db, "commit"), \
					patch.object(frappe.db, "rollback", lambda *, save_point=None: undo(save_point=save_point or "ut_asked")):
				getattr(api, cmd)(**kwargs)
		finally:
			frappe.local.request = None
		return calls

	def test_a_cancellation_lost_after_its_link_was_annulled_is_made_again(self):
		booking = frappe.db.get_value("Folio", self.folio_name, "reservation")
		calls = self.asked("cancel_reservation", "kamra.assistant_changes.on_link_annulled",
		                   frappe.QueryDeadlockError, reservation=booking)
		self.assertEqual(calls, [f"cancel {self.first}"] * 2)
		self.assertEqual(frappe.db.get_value("Reservation", booking, "status"), "Cancelled")
		self.assertEqual(self.state(self.first), "Annulled")

	def test_a_link_that_waited_too_long_to_be_saved_leaves_none_alive_there_nor_open_here(self):
		calls, real = [], localization.cancel_gateway_link
		with patch.object(localization, "cancel_gateway_link",
		                  side_effect=lambda pack, settings, link: calls.append(link) or real(pack, settings, link)), \
				self.assertRaisesRegex(frappe.ValidationError, NOTHING_SAVED):
			self.asked("folio_payment_link", "kamra.payments._record_open", frappe.QueryTimeoutError,
			           folio=self.folio_name, amount=25)
		self.assertEqual(calls, [self.first, "plr_new"])
		self.assertEqual(self.state(self.first), "Replaced")
		self.assertIsNone(self.state("plr_new"))
		self.assertFalse(frappe.db.get_value("Folio", self.folio_name, "payment_link_id"))

	def test_an_old_link_annulled_there_reads_annulled_here_though_its_record_waited_too_long_twice(self):
		"""The new link waited too long to be saved, and so did the old one's annulment after it: the gateway no longer
		charges the old one, and Kamra says so, now or as soon as a worker can write it."""
		real = payments._annulled
		for later, ends_in in ((1, "Replaced"), (3, "Open")):
			waited = []

			def waits(*args, **kwargs):
				waited.append(1)
				if 1 < len(waited) <= 1 + later:  # the first one goes with the request; then each time it waits
					raise frappe.QueryTimeoutError("1205")
				return real(*args, **kwargs)

			frappe.db.savepoint("ut_twice")
			with patch.object(payments, "_annulled", waits), patch.object(frappe, "enqueue") as worker, \
					self.assertRaisesRegex(frappe.ValidationError, NOTHING_SAVED):
				self.asked("folio_payment_link", "kamra.payments._record_open", frappe.QueryTimeoutError,
				           folio=self.folio_name, amount=25)
			self.assertEqual(self.state(self.first), ends_in)
			if ends_in == "Open":
				self.assertEqual(worker.call_args.args, ("kamra.payments.keep_annulled",))
				frappe.get_attr(worker.call_args.args[0])(**worker.call_args.kwargs)
				self.assertEqual(self.state(self.first), "Replaced")
			else:
				worker.assert_not_called()
			self.assertIsNone(self.state("plr_new"))
			frappe.db.rollback(save_point="ut_twice")
