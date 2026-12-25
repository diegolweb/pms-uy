# Copyright (c) 2026, HeyKoala and contributors
# For license information, please see license.txt

"""The cash forecast is a read whoever calls it (L68b-d-2, HR lote 68): the bills of the stays due out it works out by
posting and rolling back (api._checkout_projection) run as a read (kamra.reads), so a row another writer held is worked
out again and at worst costs that figure, as on the screen. Called from code (the MCP tool, a script) it was not, and a
deadlock with a save at the same time failed the whole forecast (QueryDeadlockError, 1213)."""

from unittest.mock import patch

import frappe
from frappe.utils import add_days, nowdate

from kamra import api, books
from kamra.reads import reading_now
from kamra.tests.audit_fixtures import AuditTestCase, d, make_property, make_reservation, make_room, make_room_type

PROP = "UT L68b Forecast Reads"


class TestForecastReads(AuditTestCase):
	properties = (PROP,)

	def test_the_forecast_called_from_code_works_the_bills_out_as_a_read(self):
		seen = []

		def balances(names, *args, **kwargs):
			seen.append(reading_now())
			return {}

		make_property(PROP, business_date=d(0))
		self.assertFalse(reading_now())
		with patch.object(api, "_stay_balances", side_effect=balances):
			books.cash_forecast(PROP, 5)
		self.assertTrue(seen)
		self.assertEqual(set(seen), {True})
		self.assertFalse(reading_now())  # and only while it reads

	def test_the_forecast_called_after_a_rollback_to_a_savepoint_keeps_what_was_written_before_it(self):
		"""68N-8 (review 68u, 🟡 2): Frappe sets its count of writes to 0 when it rolls back to a savepoint, so a forecast
		called after one (a batch of MCP calls, a script) took the transaction for empty, and the bill of a stay due out
		it works out (api._checkout_projection) rolled back all of it, what the request had written before too."""
		today = nowdate()  # the forecast's days are the calendar's
		make_property(PROP, business_date=today)
		rt = make_room_type(PROP, code="UTF")
		x = make_reservation(PROP, rt, today, add_days(today, 2), status="Checked In", room=make_room(PROP, rt, "UTF1")).name
		# what it costs, not paid: its bill is worked out (api._stay_balances), not taken as settled
		frappe.db.set_value("Reservation", x, {"special_requests": "UT kept", "amount_after_tax": 2000})
		frappe.db.savepoint("ut_batch_call")
		frappe.db.set_value("Reservation", x, "special_requests", "UT undone")
		frappe.db.rollback(save_point="ut_batch_call")
		self.assertEqual(frappe.db.transaction_writes, 0)  # what Frappe still counts
		seen = []
		real = api._checkout_projection

		def projection(names, *args, **kwargs):
			seen.append(list(names))
			return real(names, *args, **kwargs)

		with patch.object(api, "_checkout_projection", side_effect=projection):
			books.cash_forecast(PROP, 5)
		self.assertIn([x], seen)  # it worked the stay's bill out, as a read
		self.assertEqual(frappe.db.get_value("Reservation", x, "special_requests"), "UT kept")
		self.assertEqual(frappe.db.get_value("Reservation", x, "status"), "Checked In")
