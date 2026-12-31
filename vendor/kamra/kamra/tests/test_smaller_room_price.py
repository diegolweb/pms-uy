"""A room type marked full_price_while_smaller_free (HR-483, D-HR-151): a party
smaller than the room pays the full-room price while a smaller room type that
sleeps it can be sold for the stay, and the price for its size only when none
can. What the booking page shows is what is booked, billed and charged; a
party priced otherwise between the search and the booking is refused
(PriceChanged). The channel sync still prices the party (HR-483b does Booking).

Runs with `bench run-tests --module kamra.tests.test_smaller_room_price`.
"""

from __future__ import annotations

import frappe
from frappe.utils import get_system_timezone

from kamra import api, channel_ari, folio, public_api, rates, settings
from kamra.scripts import seed_history
from kamra.tests.audit_fixtures import (
	TODAY,
	AuditTestCase,
	d,
	ensure_user,
	make_property,
	make_reservation,
	make_room,
	make_room_type,
)

PROP = "UT Smaller Room Price"
PHONE = "919800048301"


class TestSmallerRoomPrice(AuditTestCase):
	properties = (PROP,)

	def setUp(self):
		super().setUp()
		frappe.local.lang = "en"
		make_property(PROP, booking_engine_enabled=1, booking_payment_mode="Advance percent",
		              advance_percent=20, booking_mode="Instant", hold_minutes=60,
		              minimum_nights=1, maximum_nights=0, cleaning_fee=0, registration_fee=0)
		# the triple: 100 for two, +30 up to three (D-HR-81), with the rule on
		self.trp = make_room_type(
			PROP, "TRP", base_price=100, base_occupancy=2, adults_capacity=3, children_capacity=2,
			max_total_occupants=3, extra_adult_price=30, child_price=30,
			children_within_base_occupancy=1, single_occupancy_price=0,
			full_price_while_smaller_free=1)
		self.dbl = make_room_type(PROP, "DBL", base_price=90, base_occupancy=2, adults_capacity=2,
		                          children_capacity=1, max_total_occupants=2)
		self.apt = make_room_type(PROP, "APT", base_price=200, base_occupancy=2, adults_capacity=5,
		                          children_capacity=4, max_total_occupants=5)
		for n in ("T1", "T2", "T3", "T4"):
			make_room(PROP, self.trp, n)
		self.doubles = [make_room(PROP, self.dbl, n) for n in ("D1", "D2")]
		make_room(PROP, self.apt, "A1")
		for rt in (self.trp, self.dbl, self.apt):
			frappe.clear_document_cache("Room Type", rt)
		self.ci, self.co = d(20), d(22)  # two nights

	def sell_the_doubles(self):
		for room in self.doubles:
			make_reservation(PROP, self.dbl, self.ci, self.co, room=room)

	def row(self, adults: int) -> dict:
		(row,) = [r for r in public_api.search_stay(PROP, self.ci, self.co, adults, 0)
		          if r["room_type"] == self.trp]
		self.assertTrue(row["available"], row.get("reason"))
		return row

	def night(self, adults: int) -> float:
		q = self.row(adults)["quote"]
		return q["room_total"] / q["nights"]

	def book(self, adults: int, **kw) -> dict:
		return public_api.book(property=PROP, room_type=self.trp, check_in_date=self.ci,
		                       check_out_date=self.co, guest_name="UT Smaller Guest", phone=PHONE,
		                       email="smaller-guest@example.com", adults=adults, **kw)

	def assert_booked_as_searched(self, adults: int, rate: float):
		q = self.row(adults)["quote"]
		self.assertEqual(q["room_total"], 2 * rate)
		out = self.book(adults, seen_priced_guests=q["priced_guests"])
		self.assertAlmostEqual(out["amount_after_tax"], q["amount_after_tax"], places=2)
		self.assertAlmostEqual(out["advance_due"], q["advance_due"], places=2)
		self.assertGreater(out["advance_due"], 0)
		nights = frappe.get_all("Reservation Night Rate", filters={"parent": out["reservation"]},
		                        pluck="rate", order_by="stay_date asc")
		self.assertEqual([float(r) for r in nights], [rate, rate])

	def test_1_two_guests_with_a_double_free_pay_the_triple_full(self):
		self.assertEqual(self.row(2)["quote"]["priced_guests"], 3)
		# the desk's booking dialog shows the nights the booking is saved at
		opts = rates.rate_options(PROP, self.trp, self.ci, self.co, adults=2)
		self.assertEqual([n["rate"] for n in opts["nights"]], [130, 130])
		self.assertEqual(sum(n["rate"] for n in opts["nights"]), opts["plain"]["room_total"])
		self.assert_booked_as_searched(2, 130)

	def test_2_two_guests_with_both_doubles_sold_pay_the_price_for_two(self):
		self.sell_the_doubles()
		self.assertEqual(self.row(2)["quote"]["priced_guests"], 2)
		self.assert_booked_as_searched(2, 100)

	def test_2b_the_desk_is_told_why_two_guests_pay_the_whole_triple(self):
		"""In a season that sets 190 for two, the triple's nights are 230 while a
		double is left - here only by moving another booking - and the screen says
		for how many and because of which room; with none left, 190 and no reason."""
		frappe.get_doc({"doctype": "Season", "property": PROP, "season_name": "UT January",
		                "room_type": self.trp, "start_date": self.ci, "end_date": self.co,
		                "adjustment_type": "Absolute", "adjustment_value": 190,
		                "priced_by_occupancy": 1, "extra_adult_price": 40, "child_price": 40,
		                "priority": 10}).insert(ignore_permissions=True)
		make_reservation(PROP, self.dbl, self.ci, d(21), room=self.doubles[0])
		make_reservation(PROP, self.dbl, d(21), self.co, room=self.doubles[1])
		self.assertEqual(api.rooms_to_sell(PROP, self.ci, self.co)[self.dbl]["by_moving"], True)

		def told(adults=2, **kwargs):
			opts = rates.rate_options(PROP, self.trp, self.ci, self.co, adults=adults, **kwargs)
			return [n["after_season"] for n in opts["nights"]], opts["full_price"]

		names = {rt: frappe.db.get_value("Room Type", rt, "room_type_name") for rt in (self.trp, self.dbl)}
		self.assertEqual(told(), ([230, 230], {
			"room_type": names[self.trp], "guests": 3, "smaller": names[self.dbl]}))
		self.assertEqual(told(adults=3), ([230, 230], None))
		self.assertEqual(told(booked_via="Booking.com"), ([190, 190], None))
		make_reservation(PROP, self.dbl, self.ci, self.co)
		self.assertEqual(told(), ([190, 190], None))

	def test_2c_a_guest_with_no_booking_counts_only_a_double_to_give_right_now(self):
		"""D-HR-232: with no double to give for the whole stay right now - dirty, or free only by moving another
		booking - two walking in pay the triple as a double: quoted, night by night, saved and collected. A booking
		for the same dates, and anything later, still pays it whole."""
		self._stack.enter_context(seed_history.simulated_past())
		seed_history.at(TODAY, 15)
		frappe.db.set_value("Property", PROP, {"business_date": TODAY, "timezone": get_system_timezone()})
		settings.write_kv(PROP, "use_cashier_tills", 0)
		settings.clear_cache(PROP)
		self.addCleanup(settings.clear_cache, PROP)
		self.ci, self.co = d(0), d(2)
		triples = iter(frappe.get_all("Room", {"room_type": self.trp}, pluck="name", order_by="room_number"))

		def clean(status):
			for room in self.doubles:
				frappe.db.set_value("Room", room, "housekeeping_status", status)

		def seen(arriving, adults=2, ci=None, co=None):
			dates = (ci or self.ci, co or self.co)
			opts = rates.rate_options(PROP, self.trp, *dates, adults=adults, arriving=arriving)
			total = api.get_quote(PROP, self.trp, *dates, adults=adults, arriving=arriving)["amount_after_tax"]
			self.assertEqual((sum(n["rate"] for n in opts["nights"]), opts["plain"]["amount_after_tax"]), (total, total))
			self.assertEqual(bool(opts["full_price"]), total == 260 and adults < 3)
			return total

		def arrives(adults=2):
			total = seen(1, adults)
			out = api.walk_in(PROP, self.trp, next(triples), self.co, f"UT Walks In {adults}", adults=adults,
			                  payment_mode="Cash", payment_amount=total, defer_check_in=1)
			res = frappe.get_doc("Reservation", out["reservation"])
			self.assertEqual([res.amount_after_tax, sum(n.rate for n in res.night_rates)], [total, total])
			self.assertEqual(frappe.db.get_value("Folio Payment", {"parent": out["folio"]}, "amount"), total)
			res.special_requests = "UT"
			res.save(ignore_permissions=True)  # what was sold does not change
			self.assertEqual(res.amount_after_tax, total)
			return total

		clean("Clean")
		self.assertEqual((arrives(), seen(0)), (260, 260))
		clean("Dirty")
		self.assertEqual((arrives(), seen(0)), (200, 260))
		clean("Clean")
		make_reservation(PROP, self.dbl, self.ci, d(1), room=self.doubles[0])
		make_reservation(PROP, self.dbl, d(1), self.co, room=self.doubles[1])
		self.assertTrue(api.rooms_to_sell(PROP, self.ci, self.co)[self.dbl]["by_moving"])
		self.assertEqual((arrives(), seen(0)), (200, 260))
		self.assertEqual(arrives(3), 260)
		self.assertEqual(seen(1, ci=d(20), co=d(22)), 260)  # not today: a booking like any other
		self.assertIsNone(frappe.flags.get("kamra_arrives_now"))

	def test_2d_the_total_on_screen_is_the_one_saved_or_nothing_is(self):
		"""The last double sold, or freed, between the quote and the save moves the triple: with expected_total the
		booking is refused with both figures and the request takes it all back; asked again at the new one, it is
		saved. A repeat of one already saved is never refused, and without a figure nothing changes."""
		def ask(total, **kw):
			return api.create_booking(PROP, self.trp, self.ci, self.co, "UT Shown Total", adults=2,
			                          expected_total=total, **kw)

		def refused(total, now):
			held = frappe.db.count("Reservation", {"property": PROP}), frappe.db.count("Guest")
			frappe.db.savepoint("request")
			with self.assertRaises(api.PriceConfirmationRequired) as no:
				ask(total)
			for figure in (total, now):
				self.assertIn(str(figure), str(no.exception))
			frappe.db.rollback(save_point="request")
			self.assertEqual((frappe.db.count("Reservation", {"property": PROP}), frappe.db.count("Guest")), held)

		def quoted():
			return api.get_quote(PROP, self.trp, self.ci, self.co, adults=2)["amount_after_tax"]

		self.assertEqual(quoted(), 260)
		self.sell_the_doubles()
		refused(260, 200)
		self.assertEqual(ask(quoted(), idempotency_key="ut-shown-total")["amount_after_tax"], 200)
		frappe.db.set_value("Reservation", {"property": PROP, "room": self.doubles[0]}, "status", "Cancelled")
		refused(200, 260)
		again = ask(260, idempotency_key="ut-shown-total")  # its answer was lost, and the price moved since
		self.assertEqual((again["amount_after_tax"], again["idempotent_replay"]), (200, 1))
		self.assertEqual(ask(None)["amount_after_tax"], 260)

	def test_3_a_double_that_cannot_take_the_stay_does_not_count(self):
		frappe.get_doc({"doctype": "Season", "property": PROP, "season_name": "UT Double Min",
		                "room_type": self.dbl, "start_date": self.ci, "end_date": self.co,
		                "adjustment_type": "Absolute", "adjustment_value": 90, "minimum_nights": 3,
		                "priority": 10}).insert(ignore_permissions=True)
		self.assertEqual(self.night(2), 100)

	def test_4_three_guests_always_pay_the_price_for_three(self):
		self.assertEqual(self.night(3), 130)
		self.sell_the_doubles()
		self.assertEqual(self.night(3), 130)

	def test_5_one_guest_as_two(self):
		self.assertEqual(self.night(1), 130)
		self.sell_the_doubles()
		self.assertEqual(self.night(1), 100)

	def test_6_the_last_double_sold_after_the_search_refuses_the_booking(self):
		seen = self.row(2)["quote"]["priced_guests"]
		self.assertEqual(seen, 3)
		booked = self.book(2, seen_priced_guests=seen, idempotency_key="ut-hr483-retry")
		self.sell_the_doubles()
		# a retry of a booking already made gets it back, whatever is free now
		again = self.book(2, seen_priced_guests=seen, idempotency_key="ut-hr483-retry")
		self.assertEqual((again["reservation"], again["idempotent_replay"]), (booked["reservation"], 1))
		before = frappe.db.count("Reservation", {"property": PROP})
		with self.assertRaises(public_api.PriceChanged):
			self.book(2, seen_priced_guests=seen)
		self.assertEqual(frappe.db.count("Reservation", {"property": PROP}), before)

	def test_7_the_channel_sync_still_prices_the_party(self):
		self.assertEqual(channel_ari._plan_night_rate(PROP, self.trp, None, self.ci, adults=2), 100)

	def as_the_desk(self):
		desk = "ut-smaller-desk@example.com"
		ensure_user(desk, ["Front Desk"])
		frappe.set_user(desk)  # nosemgrep: frappe-setuser -- the counter books with its own role
		self.addCleanup(frappe.set_user, "Administrator")

	def group(self, *types, **kw) -> dict:
		return api.create_group_booking(
			PROP, "UT Several", self.ci, self.co, [{"room_type": rt, "count": 1, "adults": 2} if isinstance(rt, str) else rt
			                                       for rt in types],
			"UT Several", phone="+59899000381", short_stay=1, **kw)

	def saved(self, names, field="amount_after_tax") -> list:
		return [frappe.db.get_value("Reservation", name, field) for name in names]

	def test_8_several_rooms_are_saved_at_the_price_shown_whatever_their_order(self):
		"""81A: the last double of the same booking does not lower the triple's price: it was free when the
		desk was quoted, as on the web (book_rooms)."""
		self.as_the_desk()
		dbl, trp = self.dbl, self.trp
		price = {dbl: 180, trp: 260}  # two nights; the triple whole
		for free, types, triple in (
				(1, [dbl, trp], 260), (1, [trp, dbl], 260),
				(1, [dbl, trp, trp], 260), (1, [trp, dbl, trp], 260),
				(2, [dbl, dbl, trp], 260), (2, [dbl, trp, dbl], 260), (2, [dbl, trp], 260),
				(0, [trp, trp], 200), (0, [trp], 200), (1, [trp], 260), (1, [dbl], 180)):
			with self.subTest(free=free, types=types):
				frappe.db.savepoint("ut_several")
				try:
					for room in self.doubles[free:]:
						make_reservation(PROP, dbl, self.ci, self.co, room=room)
					shown = [api.get_quote(PROP, rt, self.ci, self.co, adults=2, short_stay=1)["amount_after_tax"]
					         for rt in types]
					out = self.group(*types)
					self.assertEqual((out["skipped"], self.saved(out["created"], "room_type")), ([], types))
					self.assertEqual(shown, [{**price, trp: triple}[rt] for rt in types])
					self.assertEqual(self.saved(out["created"]), shown)
					# saved again, each keeps its price
					for name in out["created"]:
						frappe.get_doc("Reservation", name).save(ignore_permissions=True)
					self.assertEqual(self.saved(out["created"]), shown)
				finally:
					frappe.db.rollback(save_point="ut_several")

	def test_9_the_rows_keep_their_order_their_prices_and_their_main_room(self):
		self.as_the_desk()
		dbl, trp = self.dbl, self.trp
		# no main room: the group's bill hangs from the first row, as before
		out = self.group(dbl, trp)
		self.assertFalse(out["master_reservation"])
		first = frappe.get_all("Reservation", filters={"group_booking": out["group_booking"]}, pluck="name",
		                       order_by="creation asc")
		self.assertEqual(first, out["created"])
		bill = folio.open_group_folio(out["group_booking"])
		self.assertEqual(frappe.db.get_value("Folio", bill, "reservation"), out["created"][0])
		# with one: the row asked for; and what cannot be booked is said in its row's order
		self.ci, self.co = d(30), d(32)
		out = self.group(dbl, dbl, dbl, trp, "UT Nothing", master_index=0)
		self.assertEqual(self.saved(out["created"], "room_type"), [dbl, dbl, trp])
		self.assertEqual([x["room_type"] for x in out["skipped"]], [dbl, "UT Nothing"])
		self.assertEqual(out["master_reservation"], out["created"][0])
		self.ci, self.co = d(40), d(42)
		out = self.group(dbl, trp, dbl, master_index=1)
		self.assertEqual(out["master_reservation"], out["created"][1])
		# what a site sold it for, split by row; the last one takes the rounding
		self.ci, self.co = d(50), d(52)
		out = self.group(dbl, trp, booked_via="Booking.com", ota_ref="UT81A", ota_total=333.33)
		self.assertEqual(self.saved(out["created"]), [157.89, 175.44])  # 180 : 200, the party's price

	def test_10_nights_priced_by_hand_stay_on_their_row(self):
		dbl, trp = self.dbl, self.trp
		hand = [{"date": self.ci, "price": 50}, {"date": d(21), "price": 60}]
		out = self.group({"room_type": dbl, "count": 1, "adults": 2, "night_prices": hand}, trp)
		self.assertEqual(self.saved(out["created"]), [110, 260])

	def test_11_a_group_already_saved_keeps_its_price(self):
		"""One made before 81A, its double first: the triple stays at the price for two it was saved at."""
		make_reservation(PROP, self.dbl, self.ci, self.co, room=self.doubles[0])
		out = self.group(self.dbl)
		old = api.create_booking(PROP, self.trp, self.ci, self.co, "UT Several", phone="+59899000381",
		                         group_booking=out["group_booking"])["reservation"]
		self.assertEqual(self.saved([old]), [200])
		frappe.get_doc("Reservation", old).save(ignore_permissions=True)
		self.assertEqual(self.saved([old]), [200])

	def test_12_a_group_s_own_block_does_not_lower_its_triple(self):
		"""The rooming list saves what the block was shown at, the last double being in that same block."""
		make_reservation(PROP, self.dbl, self.ci, self.co, room=self.doubles[0])
		for types in ([self.dbl, self.trp], [self.trp, self.dbl]):
			frappe.db.savepoint("ut_block")
			blocks = [{"room_type": rt, "rooms_blocked": 1} for rt in types]
			shown = [r["total"] for r in api.group_price_preview(PROP, self.ci, self.co, blocks)["rows"]]
			out = api.create_group_with_rooming_list(PROP, "UT Block", self.ci, self.co, blocks, [
				{"room_type": rt, "guest_name": f"UT Block {i}", "others": "UT Other"} for i, rt in enumerate(types)],
				master_index=0, master_pays="Room only")
			self.assertEqual((self.saved(out["created"], "room_type"), out["master_reservation"]), (types, out["created"][0]))
			self.assertEqual(sorted(shown), [180, 260])
			self.assertEqual(self.saved(out["created"]), shown)
			told = api.group_quotation(out["group_booking"])["prices"]
			self.assertEqual(([r["total"] for r in told["rows"]], told["total"]), (shown, 440))
			frappe.db.rollback(save_point="ut_block")
