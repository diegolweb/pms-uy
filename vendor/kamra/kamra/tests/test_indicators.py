"""Indicators on a site: how far its figures reach around the hotel's close, and
the nights its occupancy does not count yet."""

from __future__ import annotations

from datetime import datetime
from unittest.mock import patch

import frappe

from kamra import folio as folio_mod
from kamra.indicators import indicators
from kamra.reports import budget_vs_actual
from kamra.tests.audit_fixtures import (
	PROP_A,
	AuditTestCase,
	make_property,
	make_reservation,
	make_room,
	make_room_type,
)


class TestIndicators(AuditTestCase):
	properties = (PROP_A,)

	def setUp(self):
		super().setUp()
		self.at("2031-06-02", "kamra.folio", "kamra.business_date", "kamra.ledger")
		make_property(PROP_A, business_date="2031-05-30")
		rt = make_room_type(PROP_A, "STD", base_price=100)
		rooms = [make_room(PROP_A, rt, n) for n in ("101", "102")]
		# both rooms sold on 30 and 31 May and 1 June
		self.stays = [make_reservation(PROP_A, rt, "2031-05-30", "2031-06-04", status="Checked In", room=r)
		              for r in rooms]

	def close(self, *days: str, stays=None):
		"""Night by night, what the night audit does: post it and roll the date."""
		for day in days:
			for res in stays or self.stays:
				folio_mod.post_room_night(res, day)
			frappe.db.set_value("Property", PROP_A, "business_date", str(frappe.utils.add_days(day, 1)))
			frappe.clear_document_cache("Property", PROP_A)

	def look(self, clock: str, period: str | None = None) -> dict:
		with patch("frappe.utils.now_datetime", return_value=datetime.fromisoformat(f"2031-06-02 {clock}")):
			return indicators(PROP_A, period)

	def test_the_figures_reach_the_last_closed_day(self):
		self.close("2031-05-30", "2031-05-31")
		for clock in ("02:00", "05:59", "06:01"):  # past midnight and not closed: 1 June does not count yet
			out = self.look(clock)
			self.assertEqual((out["period"], out["month"], out["window"]), ("2031-06", None, None), clock)
			self.assertEqual((out["week"]["to"], out["week"]["occupancy_pct"]), ("2031-05-31", 28.6), clock)
			self.assertEqual(out["today"], "2031-06-02", clock)
			may = self.look(clock, "2031-05")
			self.assertEqual((may["month"]["rooms_sold"], may["window"]["to"]), (4, "2031-05-31"), clock)
		self.close("2031-06-01")
		for clock in ("02:00", "05:59", "06:01"):  # closed, by hand or at its time
			out = self.look(clock)
			self.assertEqual(out["window"], {"from": "2031-06-01", "to": "2031-06-01"}, clock)
			self.assertEqual((out["month"]["rooms_sold"], out["month"]["occupancy_pct"]), (2, 100), clock)
			self.assertEqual(out["week"]["to"], "2031-06-01", clock)

	def test_a_late_arrivals_first_night_is_told(self):
		"""Who came a day late has the first night posted at check-out: until then
		the occupancy counts one night fewer than the channels, and says so."""
		self.close("2031-05-30", stays=self.stays[:1])
		self.close("2031-05-31")
		month = self.look("12:00", "2031-05")
		self.assertEqual((month["month"]["rooms_sold"], month["totals"]["nights"]), (3, 4))
		self.assertEqual((month["month"]["unposted_nights"], month["month"]["on_books_nights"]), (1, 4))
		revenue = budget_vs_actual(PROP_A, "2031-05")
		self.assertEqual((revenue["unposted_nights"], revenue["on_books_nights"]), (1, 4))
