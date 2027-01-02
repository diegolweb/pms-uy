"""HR-378: booking pace (pickup). The rules, with no site: the ones that, if
wrong, show a false figure (sold at a moment, moved dates, nights in a
period, target / pace / status, channels, and the overview). And, on a site,
the history read back whatever the language it was saved in."""

import unittest
from datetime import date, datetime, timedelta
from unittest.mock import patch

import frappe
from frappe.utils import now_datetime

from kamra.change_log import real_value
from kamra.pickup_pace import HOLD_EXPIRY_NOTE, Change, Stay, nights_in, pace, periods, state_at
from kamra.tests.audit_fixtures import (
	PROP_A,
	AuditTestCase,
	make_property,
	make_reservation,
	make_room,
	make_room_type,
)

NOW = datetime(2026, 11, 27, 20, 0)
TODAY = date(2026, 11, 27)
WEEK_A = date(2026, 12, 28)  # a Monday: 28 Dec - 4 Jan, four nights in December and three in January
WEEK_B = date(2027, 1, 4)
ALL_YEAR = {f"{y}-{m:02d}": 50.0 for y in (2026, 2027) for m in range(1, 13)}


def ago(days: float) -> datetime:
	return NOW - timedelta(days=days)


def stay(name, check_in, nights, created, status="Confirmed", cancelled_on=None, note=None,
         source="Website", channel=None) -> Stay:
	return Stay(name, status, created, cancelled_on, note, check_in, check_in + timedelta(days=nights),
	            source, channel)


def change(at, *rows) -> Change:
	return Change(at, tuple((f, *(v if f == "status" else date.fromisoformat(v) for v in values))
	                        for f, *values in rows))


def report(stays, changes=None, rooms=10, targets=ALL_YEAR, start=WEEK_A, grain="week"):
	return pace(stays, changes or {}, now=NOW, today=TODAY, start=start, grain=grain, rooms=rooms,
	            targets=targets)


class TestPickupPace(unittest.TestCase):
	def test_sold_at_a_moment(self):
		dates = (WEEK_A, WEEK_A + timedelta(days=2))
		confirmed = stay("R1", WEEK_A, 2, ago(10))
		self.assertIsNone(state_at(confirmed, [], ago(11)))
		self.assertEqual(state_at(confirmed, [], ago(9)), dates)

		paid_later = stay("R2", WEEK_A, 2, ago(5))
		log = [change(ago(3), ("status", "Pending Payment", "Confirmed"))]
		self.assertIsNone(state_at(paid_later, log, ago(4)))
		self.assertEqual(state_at(paid_later, log, ago(2)), dates)

		expired = stay("R3", WEEK_A, 2, ago(5), status="Cancelled", cancelled_on=ago(4))
		log = [change(ago(4), ("status", "Pending Payment", "Cancelled"))]
		self.assertIsNone(state_at(expired, log, ago(4.5)))
		self.assertIsNone(state_at(expired, log, ago(1)))

		cancelled = stay("R4", WEEK_A, 2, ago(10), status="Cancelled", cancelled_on=ago(2))
		log = [change(ago(2), ("status", "Confirmed", "Cancelled"))]
		self.assertEqual(state_at(cancelled, log, ago(3)), dates)
		self.assertIsNone(state_at(cancelled, log, ago(1)))

		# no status row in the log: fall back on cancelled_on and the note
		hold = stay("R5", WEEK_A, 2, ago(10), status="Cancelled", cancelled_on=ago(2), note=HOLD_EXPIRY_NOTE)
		self.assertIsNone(state_at(hold, [], ago(3)))
		plain = stay("R6", WEEK_A, 2, ago(10), status="Cancelled", cancelled_on=ago(2), note="Guest called")
		self.assertEqual(state_at(plain, [], ago(3)), dates)
		self.assertIsNone(state_at(plain, [], ago(1)))

	def test_an_unreadable_change_leaves_what_came_after_it(self):
		held = stay("R1", WEEK_A, 2, ago(10), status="Checked In")
		self.assertIsNotNone(state_at(held, [change(ago(3), ("status", None, "Checked In"))], ago(4)))

	def test_moved_dates_move_the_pickup(self):
		moved = stay("R1", WEEK_B, 3, ago(20))
		log = {"R1": [change(ago(3), ("check_in_date", "2026-12-28", "2027-01-04"),
		                     ("check_out_date", "2026-12-31", "2027-01-07"))]}
		a, b = report([moved], log)["periods"][:2]
		self.assertEqual((a["on_books"], a["pickup_7"], a["pickup_30"]), (0, -3, 0))
		self.assertEqual((b["on_books"], b["pickup_7"], b["pickup_30"]), (3, 3, 3))

	def test_nights_in_a_period(self):
		self.assertEqual(nights_in(date(2027, 1, 2), date(2027, 1, 6), WEEK_A, WEEK_B), 2)
		self.assertEqual(nights_in(date(2027, 1, 2), date(2027, 1, 6), WEEK_B, WEEK_B + timedelta(days=7)), 2)
		self.assertEqual(nights_in(WEEK_B, WEEK_B, WEEK_B, WEEK_B + timedelta(days=7)), 0)
		self.assertEqual(periods(date(2026, 12, 30), "week")[0], (date(2026, 12, 30), WEEK_B))

	def test_target_pace_and_status(self):
		straddle = report([], rooms=25, targets={"2026-12": 85.0, "2027-01": 75.0})["periods"]
		self.assertAlmostEqual(straddle[0]["target_nights"], 25 * (4 * 0.85 + 3 * 0.75), delta=0.1)
		self.assertEqual(straddle[0]["status"], "behind")
		self.assertEqual(straddle[5]["status"], "no_target")  # 1 Feb: no February target

		weeks = [WEEK_A + timedelta(weeks=i) for i in range(5)]
		stays = [stay(f"C{i}", weeks[0], 7, ago(20)) for i in range(5)]  # 35 = the target (10 rooms x 50 %)
		stays += [stay("P0", weeks[1], 7, ago(2))]  # 7 in the last 7 days
		stays += [stay("B0", weeks[2], 5, ago(20))]  # 5, nothing lately
		stays += [stay(f"X{i}", weeks[3], 7, ago(2)) for i in range(5)]  # 35 lately: capped
		stays += [stay("N0", weeks[4], 7, ago(20)),
		          stay("N1", weeks[4], 7, ago(20), status="Cancelled", cancelled_on=ago(2))]
		log = {"N1": [change(ago(2), ("status", "Confirmed", "Cancelled"))]}
		rows = report(stays, log)["periods"]
		self.assertEqual([r["status"] for r in rows[:4]], ["covered", "on_pace", "behind", "covered"])
		self.assertEqual(rows[1]["projected_nights"], round(7 + 7 * (weeks[1] - TODAY).days / 7, 1))
		self.assertEqual(rows[3]["projected_nights"], 70)  # 35 + 35 a week would pass the 70-night capacity
		self.assertEqual((rows[4]["pickup_7"], rows[4]["projected_nights"]), (-7, 7))

	def test_channels(self):
		stays = [stay("O1", WEEK_A, 3, ago(2), source="OTA", channel="Booking.com"),
		         stay("O2", WEEK_A, 2, ago(20), source="OTA"),
		         stay("W1", WEEK_B, 4, ago(10), source="Website")]
		out = report(stays)
		self.assertEqual([(c["label"], c["kind"], c["on_books"]) for c in out["channels"]],
		                 [("Website", "source", 4), ("Booking.com", "channel", 3), ("OTA", "channel", 2)])
		for k in ("on_books", "pickup_7", "pickup_30"):
			self.assertEqual(out["totals"][k], sum(c[k] for c in out["channels"]))
			self.assertEqual(out["totals"][k], sum(p[k] for p in out["periods"]))

	def test_overview_is_the_aggregate_of_its_rows(self):
		stays = [stay("S1", WEEK_A, 4, ago(20)),
		         stay("S2", WEEK_A, 3, ago(20), status="Cancelled", cancelled_on=ago(2)),
		         stay("S3", WEEK_B, 3, ago(20)),
		         stay("S4", WEEK_B + timedelta(days=7), 7, ago(1))]
		log = {"S2": [change(ago(2), ("status", "Confirmed", "Cancelled"))],
		       "S3": [change(ago(3), ("check_in_date", "2026-12-31", "2027-01-04"),
		                     ("check_out_date", "2027-01-03", "2027-01-07"))]}
		out = report(stays, log)
		rows, s = out["periods"], out["summary"]
		self.assertEqual((s["on_books"], s["pickup_7"], s["pickup_30"]), (14, 4, 14))  # 7 in, 3 cancelled
		self.assertEqual(s["capacity"], sum(r["capacity"] for r in rows))
		self.assertEqual(s["occupancy_pct"], round(100 * 14 / s["capacity"], 1))
		self.assertEqual(s["projected_nights"], round(sum(r["projected_nights"] for r in rows), 1))
		self.assertEqual(s["target_nights"], round(sum(r["target_nights"] for r in rows), 1))
		self.assertEqual(s["target_pct"], round(100 * s["target_nights"] / s["capacity"], 1))
		self.assertEqual(s["status"], {k: sum(1 for r in rows if r["status"] == k)
		                               for k in ("behind", "on_pace", "covered")})
		self.assertEqual(report(stays, log, targets={"2026-12": 85.0})["summary"]["target_nights"], None)


def saved_as(doc, lang: str, at: datetime, **was) -> None:
	"""The Version Frappe writes when `doc` is saved in `lang` having been `was`:
	its own diff, not a copy of its words. (Under test, Frappe writes none.)"""
	from frappe.core.doctype.version.version import get_diff

	before = frappe.copy_doc(doc)
	before.name = doc.name
	before.update(was)
	with patch.object(frappe.local, "lang", lang):
		data = frappe.as_json(get_diff(before, doc))
	frappe.get_doc({"doctype": "Version", "name": frappe.generate_hash(length=10), "ref_doctype": doc.doctype,
	                "docname": doc.name, "data": data, "creation": at, "modified": at,
	                "owner": "Administrator"}).db_insert()


class TestPaceReadsTheHistoryInAnyLanguage(AuditTestCase):
	properties = (PROP_A,)

	def setUp(self):
		super().setUp()
		make_property(PROP_A)
		self.rt = make_room_type(PROP_A, "STD")
		for n in range(5):
			make_room(PROP_A, self.rt, str(101 + n))
		self.now = now_datetime()
		self.arrival = self.now.date() + timedelta(days=10)

	def booking(self, nights: int, created: float, status: str = "Confirmed", **fields):
		doc = make_reservation(PROP_A, self.rt, str(self.arrival), str(self.arrival + timedelta(days=nights)))
		frappe.db.set_value("Reservation", doc.name, {
			"status": status, "creation": self.now - timedelta(days=created), **fields}, update_modified=False)
		return frappe.get_doc("Reservation", doc.name)

	def pickup(self) -> tuple[int, int, int]:
		from kamra.reports import pickup_pace
		return tuple(pickup_pace(PROP_A)["totals"][k] for k in ("on_books", "pickup_7", "pickup_30"))

	def check(self, lang: str):
		ago = lambda days: self.now - timedelta(days=days)  # noqa: E731
		# sold 20 days ago, in house since yesterday: nothing new this week
		saved_as(self.booking(5, 20, "Checked In"), lang, ago(1), status="Confirmed")
		self.assertEqual(self.pickup(), (5, 0, 5))
		# sold 20 days ago, cancelled two days ago: three nights fewer
		saved_as(self.booking(3, 20, "Cancelled", cancelled_on=ago(2)), lang, ago(2), status="Confirmed")
		self.assertEqual(self.pickup(), (5, -3, 5))
		# asked for 20 days ago, paid three days ago: new this week
		saved_as(self.booking(2, 20), lang, ago(3), status="Pending Payment")
		self.assertEqual(self.pickup(), (7, -1, 7))
		# two nights longer since yesterday, with the site's dates day first
		with patch.object(frappe.local, "user_date_format", "dd-mm-yyyy"):
			longer = self.booking(4, 20)
			saved_as(longer, lang, ago(1), check_out_date=self.arrival + timedelta(days=2))
			self.assertEqual(self.pickup(), (11, 1, 11))

	def test_saved_in_spanish(self):
		self.check("es")

	def test_saved_in_portuguese(self):
		self.check("pt")

	def test_every_status_reads_back(self):
		"""In the three languages of the hotel, as Frappe stores it and as any
		other context of the catalog says it. Two statuses with one word turn
		this red: then that word cannot be read."""
		from frappe.translate import get_all_translations
		for doctype in ("Reservation", "Housekeeping Task"):
			for option in frappe.get_meta(doctype).get_field("status").options.split("\n"):
				for lang in ("es", "pt", "en"):
					words = {frappe._(option, lang=lang, context=doctype)}
					words |= {v for k, v in get_all_translations(lang).items()
					          if k == option or (k.startswith(f"{option}:") and "{" not in k)}
					for word in words:
						self.assertEqual(real_value(doctype, "status", word), option, (lang, word))

	def test_a_word_for_two_statuses_is_not_guessed(self):
		frappe.local.request_cache.clear()
		self.addCleanup(frappe.local.request_cache.clear)
		with patch("frappe.translate.get_all_translations",
		           return_value={"Held": "Tomada", "Confirmed": "Tomada", "Cancelled": "Cancelada"}):
			self.assertIsNone(real_value("Reservation", "status", "Tomada"))
			self.assertIsNone(real_value("Reservation", "status", "Otra"))
			self.assertEqual(real_value("Reservation", "status", "Cancelada"), "Cancelled")

	def test_cleaning_times_saved_in_spanish(self):
		from kamra.rooms import _minutes, _task_timeline
		room = frappe.db.get_value("Room", {"property": PROP_A, "room_number": "101"})
		task = frappe.get_doc({"doctype": "Housekeeping Task", "property": PROP_A, "room": room,
		                       "task_type": "Checkout Clean"}).insert(ignore_permissions=True)
		at = self.now - timedelta(hours=3)
		for was, status, minutes in (("Pending", "In Progress", 0), ("In Progress", "Done", 25), ("Done", "Verified", 40)):
			task.status = status
			saved_as(task, "es", at + timedelta(minutes=minutes), status=was)
		got = _task_timeline([task.name]).get(task.name, {})
		self.assertEqual(set(got), {"started", "done", "verified"})
		self.assertEqual(_minutes(got["started"]["at"], got["done"]["at"]), 25)


if __name__ == "__main__":
	unittest.main()
