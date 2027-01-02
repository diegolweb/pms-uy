"""Tickets: who has it, who solved it, the timeline, the old backlog."""

from __future__ import annotations

import frappe
from frappe.utils import add_to_date, now_datetime

from kamra import reports, tickets
from kamra.tests.audit_fixtures import (
	PROP_A,
	PROP_B,
	TODAY,
	AuditTestCase,
	d,
	ensure_user,
	make_property,
	make_reservation,
	make_room,
	make_room_type,
)


def stamped_day(ticket: str) -> str:
	"""The site-clock day the ticket was stamped on (`creation`), the day sla_report filters by.

	Taken from the row, never at import: a date computed when the module loads can be a different day
	by the time the test creates the ticket (a suite that crosses the site's midnight)."""
	return str(frappe.db.get_value("Service Ticket", ticket, "creation").date())


class TicketTrackingTestCase(AuditTestCase):
	properties = (PROP_A, PROP_B)
	DESK = "ut.tkt.desk@test.local"
	HK = "ut.tkt.hk@test.local"
	LAW = "ut.tkt.nobody@test.local"

	def setUp(self):
		super().setUp()
		self.at(TODAY)
		make_property(PROP_A, business_date=TODAY)
		ensure_user(self.DESK, ["Front Desk"])
		ensure_user(self.HK, ["Housekeeping"])
		ensure_user(self.LAW, ["Accounts User"])

	def ticket(self, **kw):
		frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- fixture
		doc = frappe.get_doc(dict({
			"doctype": "Service Ticket", "property": PROP_A, "subject": "UT towels",
			"category": "Housekeeping", "priority": "Medium"}, **kw)).insert(ignore_permissions=True)
		return doc.name

	def as_user(self, u):
		frappe.set_user(u)  # nosemgrep: frappe-setuser -- the staff persona

	def test_creation_is_on_the_timeline(self):
		t = self.ticket()
		self.as_user(self.DESK)
		d = tickets.ticket_detail(t)
		self.assertEqual([e["kind"] for e in d["events"]], ["Created"])

	def test_assign_records_who_and_when(self):
		t = self.ticket()
		self.as_user(self.DESK)
		d = tickets.assign_ticket(t, self.HK)
		self.assertEqual(d["assigned_to_user"], self.HK)
		self.assertEqual(d["assigned_by"], self.DESK)
		self.assertTrue(d["assigned_at"])
		self.assertTrue(d["first_response_at"])
		ev = [e for e in d["events"] if e["kind"] == "Assigned"][0]
		self.assertEqual((ev["by"], ev["to_value"]), (self.DESK, self.HK))

	def test_cannot_assign_to_someone_without_a_ticket_role(self):
		t = self.ticket()
		self.as_user(self.DESK)
		with self.assertRaises(frappe.ValidationError):
			tickets.assign_ticket(t, self.LAW)

	def test_resolver_is_recorded_and_shows_in_the_sla_report(self):
		t = self.ticket()
		self.as_user(self.HK)
		tickets.claim_ticket(t)
		d = tickets.resolve_ticket(t, "Delivered two towels")
		self.assertEqual(d["status"], "Resolved")
		self.assertEqual(d["resolved_by"], self.HK)
		self.assertEqual(d["resolution_note"], "Delivered two towels")
		self.assertIsNotNone(d["resolve_minutes"])
		self.as_user("Administrator")
		day = stamped_day(t)
		rep = reports.sla_report(PROP_A, day, day)
		self.assertIn(self.HK, [r["user"] for r in rep["by_resolver"]])

	def test_reopen_needs_a_reason_and_is_counted(self):
		t = self.ticket()
		self.as_user(self.DESK)
		tickets.resolve_ticket(t, "fixed")
		with self.assertRaises(frappe.ValidationError):
			tickets.reopen_ticket(t, "")
		d = tickets.reopen_ticket(t, "still dripping")
		self.assertEqual(d["status"], "Open")
		self.assertEqual(d["reopened_count"], 1)
		self.assertIsNone(d["resolved_by"])
		self.assertIn("Reopened", [e["kind"] for e in d["events"]])

	def test_start_takes_an_unassigned_ticket(self):
		t = self.ticket()
		self.as_user(self.HK)
		d = tickets.start_ticket(t)
		self.assertEqual((d["status"], d["assigned_to_user"]), ("In Progress", self.HK))

	def test_cannot_assign_a_finished_ticket(self):
		t = self.ticket()
		self.as_user(self.DESK)
		tickets.resolve_ticket(t, "done")
		with self.assertRaises(frappe.ValidationError):
			tickets.assign_ticket(t, self.HK)

	def test_search_views_and_counts(self):
		a = self.ticket(subject="UT leak")
		b = self.ticket(subject="UT wifi")
		self.as_user(self.DESK)
		tickets.claim_ticket(a)
		self.assertEqual(tickets.tickets_search(PROP_A, "mine")["tickets"][0]["name"], a)
		un = [r["name"] for r in tickets.tickets_search(PROP_A, "unassigned")["tickets"]]
		self.assertIn(b, un)
		self.assertNotIn(a, un)
		self.assertEqual([r["name"] for r in tickets.tickets_search(PROP_A, "all", q="wifi")["tickets"]], [b])
		tickets.resolve_ticket(a, "done")
		out = tickets.tickets_search(PROP_A, "resolved")
		self.assertEqual([r["name"] for r in out["tickets"]], [a])
		self.assertEqual(out["tickets"][0]["resolved_by"], self.DESK)
		self.assertGreaterEqual(out["counts"]["resolved"], 1)

	def test_old_open_tickets_stay_visible(self):
		t = self.ticket(subject="UT ancient")
		frappe.db.set_value("Service Ticket", t, "creation", add_to_date(now_datetime(), days=-20),
		                    update_modified=False)
		self.as_user(self.DESK)
		old = tickets.tickets_search(PROP_A, "open", older_than_days=7)["tickets"]
		self.assertIn(t, [r["name"] for r in old])
		self.assertGreaterEqual(old[0]["age_hours"], 24 * 19)
		self.as_user("Administrator")
		today = str(now_datetime().date())  # after the ticket exists, on the site clock
		rep = reports.sla_report(PROP_A, today, today)
		self.assertIn(t, [r["name"] for r in rep["oldest_open"]])
		self.assertGreaterEqual(dict((a["label"], a["count"]) for a in rep["aging"])["Over 7 days"], 1)

	def test_legacy_ticket_without_events_still_has_a_detail(self):
		t = self.ticket()
		frappe.db.delete("Ticket Event", {"ticket": t})
		self.as_user(self.DESK)
		d = tickets.ticket_detail(t)
		self.assertEqual(d["events"][0]["kind"], "Created")

	def test_assignees_are_ticket_staff_only(self):
		self.as_user(self.DESK)
		users = {u["user"] for u in tickets.ticket_assignees(PROP_A)}
		self.assertIn(self.HK, users)
		self.assertNotIn(self.LAW, users)

	def test_the_booking_of_a_ticket_is_shown_only_to_who_may_see_bookings(self):
		rt = make_room_type(PROP_A, "STD", base_price=100)
		stays = [make_reservation(PROP_A, rt, d(1), d(3), room=make_room(PROP_A, rt, no)) for no in ("101", "102")]
		ours = {self.ticket(subject="UT stay", source="AI Agent", reservation=s.name, guest=s.guest,
		                    guest_name=s.guest_name): s for s in stays}
		text = self.ticket(subject="UT text only", description=f"Booking {stays[0].name}")
		self.as_user(self.DESK)
		with CountQueries("tabReservation") as asked:
			listed = {r["name"]: r for r in tickets.tickets_search(PROP_A, "open")["tickets"]}
		self.assertEqual(asked.n, 1)  # one for the whole list
		for t, s in ours.items():
			for got in (listed[t]["stay"], tickets.ticket_detail(t)["stay"]):
				self.assertEqual({k: str(v) for k, v in got.items()}, {
					"name": s.name, "guest_name": s.guest_name, "check_in_date": d(1), "check_out_date": d(3),
					"status": "Confirmed", "room": s.room})
			whole = tickets.ticket_detail(t)
			self.assertEqual((whole["reservation"], whole["guest"], whole["guest_name"]), (s.name, s.guest, s.guest_name))
			self.assertEqual(listed[t]["guest_name"], s.guest_name)
		self.assertLessEqual(set(ours), {r["name"] for r in tickets.tickets_search(PROP_A, q=stays[0].guest_name)["tickets"]})
		# never guessed from what it says
		self.assertIsNone(listed[text]["stay"])
		self.assertIsNone(tickets.ticket_detail(text)["stay"])
		# housekeeping works the same tickets: the room, and nothing else of the booking
		self.as_user(self.HK)
		listed = {r["name"]: r for r in tickets.tickets_search(PROP_A, "open")["tickets"]}
		for t, s in ours.items():
			# the detail as it opens, and as every action on it answers
			for got in (listed[t], tickets.ticket_detail(t), tickets.start_ticket(t), tickets.add_ticket_note(t, "Seen")):
				self.assertEqual(got["stay"], {"room": s.room})
				self.assertFalse({"reservation", "guest", "guest_name"} & set(got))
				for secret in (s.name, s.guest, s.guest_name):
					self.assertNotIn(secret, frappe.as_json(got))
		self.assertEqual(tickets.tickets_search(PROP_A, q=stays[0].guest_name)["tickets"], [])  # nor found by it

	def test_a_booking_of_another_hotel_is_not_shown(self):
		make_property(PROP_B, business_date=TODAY)
		rt = make_room_type(PROP_B, "STD", base_price=100)
		t = self.ticket(reservation=make_reservation(PROP_B, rt, d(1), d(3)).name)
		self.as_user(self.DESK)
		self.assertIsNone(tickets.ticket_detail(t)["stay"])
		self.assertIsNone(tickets.tickets_search(PROP_A, "open")["tickets"][0]["stay"])


class CountQueries:
	"""How many queries of a block read a table."""

	def __init__(self, table: str):
		self.table, self.n = table, 0

	def __enter__(self):
		from unittest.mock import patch
		real = frappe.db.sql

		def sql(query, *a, **kw):
			self.n += f"`{self.table}`" in str(query)
			return real(query, *a, **kw)
		self.patch = patch.object(frappe.db, "sql", side_effect=sql)
		self.patch.start()
		return self

	def __exit__(self, *exc):
		self.patch.stop()
