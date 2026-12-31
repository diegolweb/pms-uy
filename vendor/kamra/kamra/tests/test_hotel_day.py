"""The hotel's day is not the clock's: until the night audit closes it, past
midnight is still the same night (kamra.business_date.hotel_today). And a
booking waiting for its payment takes its room wherever the desk looks."""

from __future__ import annotations

import json

import frappe
from frappe.utils import get_system_timezone

from kamra import api, payments, public_api, rooms, settings
from kamra.business_date import advance_business_date, arrive_now, hotel_today
from kamra.folio import open_folio, run_night_audit
from kamra.kamra.doctype.reservation.reservation import InventoryRefused
from kamra.night_audit import check_arrivals_pending, check_departures_due
from kamra.scripts import seed_history
from kamra.siu.availability import ready_rooms
from kamra.tests.audit_fixtures import (
	PROP_A,
	PROP_B,
	TODAY,
	YESTERDAY,
	AuditTestCase,
	d,
	guest_folio,
	make_property,
	make_reservation,
	make_room,
	make_room_type,
)


class TestHotelDay(AuditTestCase):
	"""01:30 on TODAY; the day still open is YESTERDAY."""

	def setUp(self):
		super().setUp()
		# one clock for every module, and nothing queued
		self._stack.enter_context(seed_history.simulated_past())
		seed_history.at(TODAY, 1, 30)
		# the clock above is the site's: the property keeps the same one
		make_property(PROP_A, business_date=YESTERDAY, timezone=get_system_timezone())
		settings.write_kv(PROP_A, "use_cashier_tills", 0)
		settings.clear_cache(PROP_A)
		self.addCleanup(settings.clear_cache, PROP_A)
		self.rt = make_room_type(PROP_A, "STD", base_price=1000)
		self.rooms = [make_room(PROP_A, self.rt, f"10{i}") for i in range(1, 6)]

	def stay(self, check_in, check_out, status="Confirmed", **kw):
		return make_reservation(PROP_A, self.rt, check_in, check_out, status=status, **kw)

	def listed(self, key, date=None):
		return {r.name for r in api.front_desk_snapshot(PROP_A, date)[key]}

	def test_the_day_turns_with_the_audit_or_at_its_hour(self):
		self.assertEqual(hotel_today(PROP_A), YESTERDAY)
		seed_history.at(TODAY, 9)  # an audit held past its hour does not hide today
		self.assertEqual(hotel_today(PROP_A), TODAY)
		seed_history.at(TODAY, 1, 30)
		for open_day in (TODAY, d(-4)):  # closed already; or nobody closes the day here
			frappe.db.set_value("Property", PROP_A, "business_date", open_day)
			self.assertEqual(hotel_today(PROP_A), TODAY)

	def test_who_is_still_to_come_or_to_leave_is_on_the_list_past_midnight(self):
		tonight = self.stay(YESTERDAY, d(2))
		held = self.stay(d(-2), d(2))
		self.stay(TODAY, d(2))  # the next day's
		due = self.stay(d(-3), YESTERDAY, "Checked In", room=self.rooms[0])
		forgotten = self.stay(d(-5), d(-3), "Checked In", room=self.rooms[1])
		self.stay(d(-3), TODAY, "Checked In", room=self.rooms[2])
		self.assertEqual(self.listed("arrivals"), {tonight.name, held.name})
		self.assertEqual(self.listed("departures"), {due.name, forgotten.name})
		# the same on the room board and in the close of the day
		board = [r["stay"]["reservation"] for r in rooms.rooms_board(PROP_A)["rooms"]
		         if r["stay"] and r["stay"]["departing_today"]]
		self.assertEqual(set(board), {due.name, forgotten.name})
		self.assertEqual(check_departures_due(PROP_A, YESTERDAY)["count"], 2)
		self.assertEqual(check_arrivals_pending(PROP_A, YESTERDAY)["count"], 2)

	def test_who_leaves_on_the_calendars_day_can_be_told_apart_until_the_close(self):
		"""91D: Today lists them in a group of their own from midnight to the close, out of `in_house` and
		`calendar_today`; `departures`, which other screens count, stays the hotel's day."""
		settings.write_kv(PROP_A, "night_audit_time", "06:00")
		settings.clear_cache(PROP_A)
		due = self.stay(d(-3), YESTERDAY, "Checked In", room=self.rooms[0]).name
		early = self.stay(d(-3), TODAY, "Checked In", room=self.rooms[1]).name
		self.stay(d(-3), d(1), "Checked In", room=self.rooms[2])

		def seen():
			snap = api.front_desk_snapshot(PROP_A)
			ahead = snap["calendar_today"] if snap["calendar_today"] > snap["today"] else None
			return ({r.name for r in snap["departures"]},
			        {r.name for r in snap["in_house"] if str(r.check_out_date) == ahead})

		for day, hour, minute, expected in (
			(YESTERDAY, 23, 59, ({due}, set())),
			(TODAY, 0, 0, ({due}, {early})),
			(TODAY, 5, 0, ({due}, {early})),
			(TODAY, 6, 15, ({due, early}, set())),
		):
			with self.subTest(day=day, hour=hour):
				seed_history.at(day, hour, minute)
				self.assertEqual(seen(), expected)
		advance_business_date(PROP_A, YESTERDAY)  # closed by hand at 02:00
		seed_history.at(TODAY, 2)
		self.assertEqual(seen(), ({due, early}, set()))

	def test_who_leaves_on_the_calendars_day_goes_out_several_at_once_before_the_close(self):
		names = [self.stay(d(-3), TODAY, "Checked In", room=r).name for r in self.rooms[:2]]
		seed_history.at(TODAY, 5)
		for n in names:
			api.add_folio_payment(guest_folio(n), "Cash", api.stay_due(n))
		out = api.bulk_stays("check_out", names)["results"]  # as the boxes of Today send it
		self.assertEqual([(r["reservation"], r.get("done"), r.get("error")) for r in out], [(n, 1, None) for n in names])
		snap = api.front_desk_snapshot(PROP_A)
		self.assertFalse(set(names) & {r.name for r in snap["in_house"] + snap["departures"]})

	def test_the_assistant_is_given_one_day_only(self):
		from kamra.assistant import _desk_for_agent
		self.assertNotIn("calendar_today", _desk_for_agent(api.front_desk_snapshot(PROP_A)))

	def test_another_day_lists_who_stays_that_day(self):
		now = self.stay(d(-3), d(1), "Checked In", room=self.rooms[0])
		later = self.stay(d(4), d(6))
		self.assertEqual(self.listed("in_house"), {now.name})
		self.assertEqual(self.listed("in_house", d(5)), {later.name})
		self.assertEqual(self.listed("in_house", d(6)), set())  # gone that morning

	def test_the_night_in_course_is_on_sale_until_the_close(self):
		out = api.walk_in(PROP_A, self.rt, self.rooms[0], TODAY, "UT Night Owl", phone="+919800045901")
		stay = frappe.get_doc("Reservation", out["reservation"])
		self.assertEqual((str(stay.check_in_date), str(stay.check_out_date), stay.status, stay.nights),
		                 (YESTERDAY, TODAY, "Checked In", 1))
		self.assertIsNone(api._reverse_check_in_blocker(stay))  # no audit has run since
		booked = api.create_booking(PROP_A, self.rt, YESTERDAY, TODAY, "UT Night Call", phone="+919800045902")
		self.assertTrue(booked["reservation"])
		seed_history.at(TODAY, 9)
		with self.assertRaisesRegex(frappe.ValidationError, "already passed"):
			api.create_booking(PROP_A, self.rt, YESTERDAY, TODAY, "UT Too Late", phone="+919800045903")

	def test_a_guest_of_the_day_that_begins_pays_the_night_they_add(self):
		res = self.stay(TODAY, d(2), room=self.rooms[0])
		self.assertRaises(api.EarlyArrival, api.check_in, res.name)

	def test_a_link_paid_past_midnight_is_in_the_till_of_the_open_day(self):
		res = self.stay(d(5), d(7))
		folio = open_folio(res)
		self.assertTrue(payments.settle_payment_link(folio, "ut-link-0130", 100, reference="ut-pay-0130"))
		payments.record_gateway_refund(folio, "refund:ut-pay-0130", 100, "Payment Link", "UT")
		self.assertEqual({str(p.posting_date) for p in frappe.get_doc("Folio", folio).payments}, {YESTERDAY})

	# a booking waiting for its payment -------------------------------------

	def test_an_unpaid_booking_takes_its_room_wherever_the_desk_looks(self):
		room = self.rooms[0]
		res = self.stay(YESTERDAY, d(2), "Pending Payment", room=room)
		row = next(r for r in api.front_desk_snapshot(PROP_A)["arrivals"] if r.name == res.name)
		self.assertEqual(row.status, "Pending Payment")
		tape = api.tape_chart(PROP_A)
		bars = {r.name: [b.name for b in r["bookings"]] for r in tape["rooms"]}
		self.assertEqual((bars[room], tape["position"][0]["sold"]), ([res.name], 1))
		self.assertEqual(rooms.room_availability(room, days=3)["summary"]["booked"], 3)
		self.assertNotIn(room, [r.name for r in api._available_rooms_raw(PROP_A, self.rt, YESTERDAY, TODAY)])
		board = {r.name: r for r in rooms.rooms_board(PROP_A)["rooms"]}
		self.assertEqual(board[room]["arrival"]["status"], "Pending Payment")
		self.assertEqual(check_arrivals_pending(PROP_A, YESTERDAY)["count"], 1)
		with self.assertRaisesRegex(frappe.ValidationError, "Room is booked"):
			api.create_room_block(PROP_A, room, TODAY, d(1), "Maintenance")
		self.assertRaises(frappe.ValidationError, api.check_in, res.name)  # not before it is confirmed

	def test_the_last_room_a_stay_without_a_number_needs_cannot_be_blocked(self):
		for room in self.rooms[:3]:
			self.stay(d(3), d(5), room=room)
		self.stay(d(4), d(5))  # sold by a platform: no number yet
		block = api.create_room_block(PROP_A, self.rooms[3], d(3), d(5), "Maintenance")["name"]
		frappe.get_doc("Room Block", block).save()  # its own nights do not count against it
		with self.assertRaisesRegex(frappe.ValidationError, "Every room of this type is booked"):
			api.create_room_block(PROP_A, self.rooms[4], d(3), d(5), "Maintenance")
		api.create_room_block(PROP_A, self.rooms[4], d(3), d(4), "Maintenance")  # the night it is not needed

	def test_a_guest_past_their_departure_still_has_the_room_on_the_chart(self):
		res = self.stay(d(-5), d(-3), "Checked In", room=self.rooms[0])
		bars = [b for r in api.tape_chart(PROP_A)["rooms"] for b in r["bookings"]]
		self.assertEqual([(b.name, b.overdue) for b in bars], [(res.name, 1)])
		self.assertEqual([c["state"] for c in rooms.room_availability(self.rooms[0], days=2)["cells"]],
		                 ["booked", "free"])

	def test_what_a_bill_opens_with_goes_on_the_day_still_open(self):
		"""The extras chosen at booking, the cleaning fee and the pets, charged at 01:30: with the payment
		taken then, so the close of the day has both (L45-17)."""
		frappe.db.set_value("Property", PROP_A, {"cleaning_fee": 40, "pets_allowed": 1, "pet_charge": 15,
		                                         "pet_charge_basis": "Per stay"})
		frappe.clear_document_cache("Property", PROP_A)
		extra = frappe.get_doc({"doctype": "Experience", "property": PROP_A, "experience_name": "UT Night Bike",
		                        "price": 50}).insert(ignore_permissions=True)
		res = self.stay(d(2), d(4), pets=1, addons=[{
			"experience": extra.name, "description": "UT Night Bike", "qty": 1, "rate": 50, "amount": 50}])
		folio = open_folio(res)
		api.add_folio_payment(folio, "Cash", 50, kind="Advance")
		doc = frappe.get_doc("Folio", folio)
		self.assertEqual({r.charge_type: str(r.posting_date) for r in doc.charges},
		                 {"Misc": YESTERDAY, "Cleaning Fee": YESTERDAY, "Pet Charge": YESTERDAY})
		self.assertEqual([str(p.posting_date) for p in doc.payments], [YESTERDAY])


class TestArrivingNow(AuditTestCase):
	"""90A: a web booking made past midnight to walk in right then, for the night in course (kamra.business_date.arrives_now):
	until the hotel's day turns (here at 06:00), below any minimum of nights, only into a room free and ready, never a no
	show of the audit about to close its night, and with nothing back if it is cancelled, said before paying."""

	NIGHT, OUT = YESTERDAY, TODAY

	def setUp(self):
		super().setUp()
		frappe.local.lang = "en"
		self._stack.enter_context(seed_history.simulated_past())
		seed_history.at(TODAY, 4)
		make_property(PROP_B, country="India", timezone=get_system_timezone(), business_date=YESTERDAY,
		              booking_engine_enabled=1, booking_payment_mode="Full online", booking_mode="Instant", hold_minutes=120,
		              advance_percent=0, registration_fee=0, cleaning_fee=0, minimum_nights=3, maximum_nights=0,
		              free_cancel_days=7, cancellation_fee="Full Stay", no_show_charge="Full Stay",
		              checkin_time="14:00:00", checkout_time="11:00:00")
		settings.write_kv(PROP_B, "night_audit_time", "06:00")
		settings.write_kv(PROP_B, "use_cashier_tills", 0)
		settings.clear_cache(PROP_B)
		self.addCleanup(settings.clear_cache, PROP_B)
		self.dbl = make_room_type(PROP_B, "DBL", base_price=100, base_occupancy=2, adults_capacity=2, max_total_occupants=2)
		self.trp = make_room_type(PROP_B, "TRP", base_price=150, base_occupancy=3, adults_capacity=3, max_total_occupants=3)
		self.room = {n: make_room(PROP_B, self.dbl, n) for n in ("D1", "D2")}
		self.room["T1"] = make_room(PROP_B, self.trp, "T1")
		self.clean(*self.room)
		self.calls = 0

	def clean(self, *numbers, status="Clean"):
		for n in numbers:
			frappe.db.set_value("Room", self.room[n], "housekeeping_status", status)

	def row(self, room_type=None, check_in=None, check_out=None, **kw):
		rows = public_api.search_stay(PROP_B, check_in or self.NIGHT, check_out or self.OUT, 2, **kw)
		return next(r for r in rows if r["room_type"] == (room_type or self.dbl))

	def book(self, room_type=None, check_in=None, check_out=None, **kw):
		self.calls += 1
		return public_api.book(PROP_B, room_type or self.dbl, check_in or self.NIGHT, check_out or self.OUT,
		                       f"UT Now {self.calls}", f"+9198000901{self.calls:02d}", **kw)

	def book_rooms(self, rooms, check_in=None, check_out=None):
		self.calls += 1
		dates = (check_in or self.NIGHT, check_out or self.OUT)
		types = {t["room_type"]: t for t in public_api.search_rooms(PROP_B, *dates, sum(g for _rt, g in rooms))["types"]}
		seen = sum(types[rt]["by_guests"].get(str(g), {"amount": 1})["amount"] for rt, g in rooms)
		return public_api.book_rooms(PROP_B, json.dumps([{"room_type": rt, "guests": g} for rt, g in rooms]), *dates,
		                             f"UT Now {self.calls}", f"+9198000901{self.calls:02d}", seen_total=round(seen, 2))

	def confirm(self, out):
		"""Paid: the hold becomes a booking, as the gateway's notice leaves it."""
		res = frappe.get_doc("Reservation", out["reservation"])
		folio = open_folio(res)
		self.assertTrue(payments.settle_payment_link(folio, f"ut-{res.name}", out["advance_due"], reference=f"pay-{res.name}"))
		res.reload()
		self.assertEqual(res.status, "Confirmed")
		return res

	def room_nights(self, res):
		return [str(x) for x in frappe.get_all("Folio Charge", filters={"reservation": res.name, "charge_type": "Room"},
		                                       pluck="posting_date")]

	# (1) the clock
	def test_it_is_offered_from_midnight_until_the_hotels_day_turns(self):
		for audit, times in (("06:00", ((0, 0, 1), (2, 59, 1), (3, 0, 1), (5, 59, 1), (6, 0, 0), (14, 0, 0))),
		                     ("03:00", ((0, 0, 1), (2, 59, 1), (3, 0, 0)))):
			settings.write_kv(PROP_B, "night_audit_time", audit)
			settings.clear_cache(PROP_B)
			seed_history.at(YESTERDAY, 23, 59)
			self.assertIsNone(arrive_now(PROP_B))
			for hour, minute, offered in times:
				with self.subTest(audit=audit, at=f"{hour}:{minute:02d}"):
					seed_history.at(TODAY, hour, minute)
					self.assertEqual(public_api.showcase(PROP_B)["arrive_now"], {
						"night": YESTERDAY, "today": TODAY, "until": audit, "checkin_time": "14:00",
						"checkout_time": "11:00"} if offered else None)
					self.assertEqual(self.row()["arrives_now"], bool(offered))
			# the day turned while they were booking: the day that is over is what is said, not its minimum
			for book in (self.book, lambda: self.book_rooms([(self.dbl, 2), (self.trp, 3)])):
				self.assertRaisesRegex(frappe.ValidationError, "already passed", book)
		seed_history.at(TODAY, 2)  # closed by hand before its hour
		advance_business_date(PROP_B)
		self.assertIsNone(arrive_now(PROP_B))
		self.assertRaisesRegex(frappe.ValidationError, "already passed", self.book)

	def test_a_retry_after_the_day_turned_gets_the_booking_it_made(self):
		seed_history.at(TODAY, 5, 59)
		one = self.book(idempotency_key="ut-now-retry")
		self.calls -= 1  # the same guest
		seed_history.at(TODAY, 6, 1)
		self.assertEqual(self.book(idempotency_key="ut-now-retry")["reservation"], one["reservation"])

	# (2) the minimum of nights
	def test_only_the_night_in_course_is_sold_below_the_minimum(self):
		self.assertEqual((self.row()["available"], self.row()["rooms_left"]), (True, 2))
		one = frappe.get_doc("Reservation", self.book()["reservation"])
		self.assertEqual((one.nights, one.room, one.late_arrival), (1, self.room["D1"], 1))
		both = self.book_rooms([(self.dbl, 2), (self.trp, 3)])
		self.assertEqual(sorted(frappe.get_all("Reservation", {"group_booking": both["group_booking"]}, pluck="room")),
		                 [self.room["D2"], self.room["T1"]])
		for name in frappe.get_all("Reservation", {"property": PROP_B}, pluck="name"):
			frappe.db.set_value("Reservation", name, "status", "Cancelled")
		# tonight on its own, or tomorrow: the minimum stands, whatever the hour
		for check_in in (TODAY, d(1)):
			row = self.row(check_in=check_in, check_out=str(frappe.utils.add_days(check_in, 1)))
			self.assertEqual((row["available"], row["minimum_nights"], row["arrives_now"]), (False, 3, False))
			dates = (check_in, str(frappe.utils.add_days(check_in, 1)))
			self.assertRaisesRegex(frappe.ValidationError, "at least 3 nights", self.book, None, *dates)
			self.assertRaisesRegex(frappe.ValidationError, "at least 3 nights", self.book_rooms, [(self.dbl, 2), (self.trp, 3)], *dates)
		# and when its guest later asks for other dates
		one = self.confirm(self.book())
		one.check_in_date, one.check_out_date = d(5), d(6)
		one.flags.guest_asks_dates = True
		self.assertRaisesRegex(frappe.ValidationError, "at least 3 nights", one.save, ignore_permissions=True)

	# (3) only a room to walk into
	def test_only_a_free_and_ready_room_is_sold(self):
		self.clean("D1", status="Dirty")
		self.assertEqual(self.row()["rooms_left"], 1)
		make_reservation(PROP_B, self.dbl, d(2), d(4), room=self.room["D2"], short_stay=1)
		self.assertEqual(self.row()["rooms_left"], 1)
		self.assertEqual(self.row(check_out=d(3))["rooms_left"], 0)  # not for the whole stay
		# still to arrive tonight with no room number: the clean one is theirs
		late = make_reservation(PROP_B, self.dbl, YESTERDAY, TODAY, short_stay=1)
		self.assertEqual((self.row()["rooms_left"], self.row()["available"]), (0, False))
		self.assertRaises(InventoryRefused, self.book)
		frappe.db.set_value("Reservation", late.name, "status", "Cancelled")
		# somebody still inside past their day
		inside = make_reservation(PROP_B, self.dbl, d(-3), YESTERDAY, status="Checked In", room=self.room["D2"], short_stay=1)
		self.clean("D2")
		self.assertEqual(self.row()["rooms_left"], 0)
		frappe.db.set_value("Reservation", inside.name, "status", "Checked Out")
		self.assertEqual(self.row()["rooms_left"], 1)
		# a bed by arrangement would wait for the hotel's answer
		frappe.db.set_value("Room Type", self.dbl, "max_extra_beds", 1)
		frappe.clear_document_cache("Room Type", self.dbl)
		rows = {r["room_type"]: r for r in public_api.search_stay(PROP_B, self.NIGHT, self.OUT, 3)}
		self.assertFalse(rows[self.dbl]["available"])
		# the last one, once; and going back to correct something does not lose it
		first = self.book()
		self.assertRaises(InventoryRefused, self.book)
		self.assertEqual(self.row()["rooms_left"], 0)
		self.assertEqual(self.row(held_token=first["status_token"])["rooms_left"], 1)
		again = self.book(replaces=first["status_token"])
		self.assertEqual(frappe.db.get_value("Reservation", again["reservation"], "room"), self.room["D2"])
		self.assertEqual(frappe.db.get_value("Reservation", first["reservation"], "status"), "Cancelled")

	def test_a_smaller_room_free_but_dirty_does_not_make_two_pay_the_bigger_one_whole(self):
		"""HR-483 with a stay that arrives now: only a double the web offers them keeps the triple at its full price."""
		frappe.db.set_value("Room Type", self.trp, {"base_price": 150, "base_occupancy": 2, "extra_adult_price": 30,
		                                            "full_price_while_smaller_free": 1})
		frappe.clear_document_cache("Room Type", self.trp)

		def seen():
			types = {t["room_type"]: t for t in public_api.search_rooms(PROP_B, self.NIGHT, self.OUT, 2)["types"]}
			quote = self.row(self.trp)["quote"]
			self.assertEqual(types[self.trp]["by_guests"]["2"]["amount"], quote["amount_after_tax"])
			return quote["priced_guests"], quote["amount_after_tax"]

		self.assertEqual(seen(), (3, 180))
		self.clean("D1", "D2", status="Dirty")
		self.assertEqual((self.row()["available"], seen()), (False, (2, 150)))
		res = self.confirm(self.book(self.trp, seen_priced_guests=2))
		self.assertEqual(res.amount_after_tax, 150)
		self.clean("D1", "D2")
		res.special_requests = "UT"
		res.save(ignore_permissions=True)  # a double is clean again: what was sold does not change
		self.assertEqual(res.amount_after_tax, 150)
		self.assertRaises(public_api.PriceChanged, self.book, self.trp, seen_priced_guests=2)

	# (4) the audit about to close their night
	def test_the_audit_waits_for_them_and_charges_one_night(self):
		seed_history.at(TODAY, 5, 58)
		early, late, never = self.confirm(self.book()), self.confirm(self.book()), self.confirm(self.book(self.trp))
		seed_history.at(TODAY, 5, 59)
		api.check_in(early.name)  # without «early arrival»: their day is the night in course
		seed_history.at(TODAY, 6)
		run_night_audit(PROP_B, mode="scheduled")
		self.assertEqual({frappe.db.get_value("Reservation", r.name, "status") for r in (late, never)}, {"Confirmed"})
		seed_history.at(TODAY, 6, 20)
		self.assertIn(late.name, [r.name for r in api.front_desk_snapshot(PROP_B)["arrivals"]])
		api.check_in(late.name)
		seed_history.at(TODAY, 10)
		for res in (early, late):
			api.check_out(res.name)
			res.reload()
			self.assertEqual((res.status, len(self.room_nights(res))), ("Checked Out", 1))
		seed_history.at(d(1), 6)
		run_night_audit(PROP_B, mode="scheduled")
		self.assertEqual(frappe.db.get_value("Reservation", never.name, "status"), "No Show")

	def test_their_room_is_not_handed_out_while_they_are_on_their_way(self):
		"""Paid at 05:58 and still to come once the day has turned: whoever wants a room right then is not offered theirs,
		until its check-out hour."""
		seed_history.at(TODAY, 5, 58)
		coming = self.confirm(self.book())
		seed_history.at(TODAY, 6)
		run_night_audit(PROP_B, mode="scheduled")
		offered = lambda **kw: {r.name for r in api.free_rooms(PROP_B, self.dbl, TODAY, d(3), **kw)}  # noqa: E731
		seed_history.at(TODAY, 6, 30)
		self.assertEqual(offered(ready_now=1), {self.room["D2"]})
		self.assertEqual(ready_rooms(PROP_B, self.dbl, TODAY, d(3)), [self.room["D2"]])
		self.assertEqual(offered(), {self.room["D1"], self.room["D2"]})  # for whoever comes at 14:00, it is free
		self.assertEqual(api.rooms_to_sell(PROP_B, TODAY, d(3), ready_now=1)[self.dbl]["free"], 1)
		api.check_in(coming.name)
		self.assertEqual(frappe.db.get_value("Reservation", coming.name, ["status", "room"]), ("Checked In", self.room["D1"]))
		frappe.db.set_value("Reservation", coming.name, "status", "Confirmed")
		seed_history.at(TODAY, 11)
		self.assertEqual(offered(ready_now=1), {self.room["D1"], self.room["D2"]})

	# (5) the money
	def test_it_costs_that_night_and_nothing_goes_back(self):
		row = self.row()
		self.assertEqual([str(n["date"]) for n in row["quote"]["nightly"]], [YESTERDAY])
		self.assertEqual(row["quote"]["late_cancel_days"], 7)  # said before paying
		types = {t["room_type"]: t for t in public_api.search_rooms(PROP_B, self.NIGHT, self.OUT, 2)["types"]}
		self.assertEqual((types[self.dbl]["late_cancel_days"], types[self.dbl]["free"], types[self.dbl]["arrives_now"]), (7, 2, True))
		out = self.book()
		self.assertEqual((out["amount_after_tax"], out["advance_due"]), (row["quote"]["amount_after_tax"],) * 2)
		seed_history.at(TODAY, 6, 30)  # paid after the turn of the day, within its hold
		res = self.confirm(out)
		status = public_api.booking_status(out["status_token"])
		self.assertEqual((status["late_cancel_days"], status["arrives_now"]), (7, True))
		self.assertEqual(api.cancellation_preview(res.name)["estimated_fee"], out["amount_after_tax"])
		bell = frappe.get_all("Kamra Notification", filters={"reference_name": res.name}, pluck="subject")
		self.assertTrue([b for b in bell if b.startswith("ARRIVING NOW - ") and "D1" in b], bell)
		api.cancel_reservation(res.name)
		self.assertEqual(frappe.db.get_value("Folio", {"reservation": res.name}, "balance"), 0)  # all of it kept as the fee
		# any other booking counts its days on the calendar, as ever, at any hour
		seed_history.at(TODAY, 4)
		self.assertEqual(self.row(check_in=d(7), check_out=d(10))["quote"]["late_cancel_days"], 0)
		self.assertEqual(self.row(check_in=d(6), check_out=d(9))["quote"]["late_cancel_days"], 7)
