"""Several rooms in one web booking (search_rooms, book_rooms): all of them or
none, priced all before any is saved, one payment link for the sum of what was
saved, and the rooms go with their main room when the hold ends or the guest
goes back to correct something. One room still books as before (search_stay,
book): search_rooms quotes it to the cent as search_stay does.

Runs with `bench run-tests --module kamra.tests.test_web_rooms`.
"""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import frappe
from frappe.utils import add_to_date, now_datetime

from kamra import api, channel_payments, payments, public_api
from kamra.kamra.doctype.reservation.reservation import InventoryRefused
from kamra.reservation_state import expire_holds, replace_hold
from kamra.tests.audit_fixtures import AuditTestCase, d, make_property, make_room, make_room_type

PROP = "UT Web Rooms"
PHONE = "919800052401"


class WebRoomsCase(AuditTestCase):
	properties = (PROP,)

	def setUp(self):
		super().setUp()
		frappe.local.lang = "en"
		# India: the one Kamra pack that offers gateways; the whole stay paid online
		make_property(PROP, country="India", booking_engine_enabled=1, booking_payment_mode="Full online",
		              booking_mode="Instant", hold_minutes=30, advance_percent=0, registration_fee=0,
		              cleaning_fee=0, minimum_nights=1, maximum_nights=0)
		frappe.get_doc({"doctype": "Payment Gateway Settings", "property": PROP, "gateway": "Razorpay",
		                "enabled": 1, "test_mode": 1}).insert(ignore_permissions=True)
		# prices with cents, so a sum done anywhere but on what was saved shows
		self.dbl = make_room_type(PROP, "DBL", base_price=90.37, base_occupancy=2, adults_capacity=2,
		                          children_capacity=1, max_total_occupants=2)
		# the triple: its full price for two while a double is free (full_price_while_smaller_free)
		self.trp = make_room_type(PROP, "TRP", base_price=100.11, base_occupancy=2, adults_capacity=3,
		                          children_capacity=2, max_total_occupants=3, extra_adult_price=30.07,
		                          child_price=30, children_within_base_occupancy=1, single_occupancy_price=0,
		                          full_price_while_smaller_free=1)
		self.apt = make_room_type(PROP, "APT", base_price=200.13, base_occupancy=2, adults_capacity=5,
		                          children_capacity=4, max_total_occupants=5, extra_adult_price=20.01)
		make_room(PROP, self.dbl, "D1")
		for n in ("T1", "T2"):
			make_room(PROP, self.trp, n)
		make_room(PROP, self.apt, "A1")  # the last apartment
		for rt in (self.dbl, self.trp, self.apt):
			frappe.clear_document_cache("Room Type", rt)
		self.ci, self.co = d(20), d(23)  # three nights

	def search(self, guests: int, **kw) -> dict:
		out = public_api.search_rooms(PROP, self.ci, self.co, guests, **kw)
		return {t["room_type"]: t for t in out["types"]}

	def seen(self, rooms: list[tuple[str, int]]) -> float:
		types = self.search(sum(g for _rt, g in rooms))
		return round(sum(types[rt]["by_guests"][str(g)]["amount"] for rt, g in rooms), 2)

	def book_rooms(self, rooms: list[tuple[str, int]], **kw) -> dict:
		args = {"property": PROP, "rooms": json.dumps([{"room_type": rt, "guests": g} for rt, g in rooms]),
		        "check_in_date": self.ci, "check_out_date": self.co, "guest_name": "UT Web Party",
		        "phone": PHONE, "email": "web-party@example.com"}
		args.update(kw)
		if "seen_total" not in args:
			args["seen_total"] = self.seen(rooms)
		return public_api.book_rooms(**args)

	def rooms_of(self, out: dict) -> list:
		return frappe.get_all("Reservation", filters={"group_booking": out["group_booking"]},
		                      fields=["name", "room_type", "status", "amount_after_tax", "hold_expires_on"],
		                      order_by="name asc")

	def statuses(self, out: dict) -> set:
		return {r.status for r in self.rooms_of(out)}

	def folio(self, reservation: str):
		return frappe.db.get_value("Folio", {"reservation": reservation, "folio_type": "Guest"},
		                           ["name", "payment_link_amount", "payment_link_id"], as_dict=True)


class TestOneLinkForTheSum(WebRoomsCase):
	"""Prueba 1: the link charges the exact sum of what was saved, to the cent."""

	def test_three_rooms_one_link_for_the_sum_of_their_saved_totals(self):
		seen = self.seen([(self.dbl, 2), (self.trp, 3), (self.apt, 4)])
		out = self.book_rooms([(self.dbl, 2), (self.trp, 3), (self.apt, 4)])
		rooms = self.rooms_of(out)
		self.assertEqual(len(rooms), 3)
		saved = round(sum(float(r.amount_after_tax) for r in rooms), 2)
		self.assertEqual(saved, seen)
		self.assertEqual((out["amount_after_tax"], out["advance_due"]), (saved, saved))  # the whole stay, online
		self.assertEqual({r.hold_expires_on for r in rooms}, {rooms[0].hold_expires_on})
		self.assertEqual(frappe.db.get_value("Group Booking", out["group_booking"],
		                                     ["group_name", "master_reservation", "master_pays"]),
		                 ("UT Web Party", out["reservation"], "Room only"))
		# one link, on the main room, for all of it; the others have none
		folio = self.folio(out["reservation"])
		self.assertEqual(float(folio.payment_link_amount), saved)
		for r in rooms:
			if r.name != out["reservation"]:
				self.assertFalse(frappe.db.get_value("Folio", {"reservation": r.name, "folio_type": "Guest"},
				                                     "payment_link_url"))
		main = frappe.get_doc("Reservation", out["reservation"])
		self.assertEqual(public_api._deposit_left(main), saved)  # what the card in the web takes
		status = public_api.booking_status(out["status_token"])
		self.assertEqual((status["amount_after_tax"], status["advance_due"], status["advance_paid"]),
		                 (saved, saved, 0.0))
		self.assertEqual([(r["room_type"], r["count"], r["guests"]) for r in status["rooms"]],
		                 [(self.dbl, 1, [2]), (self.trp, 1, [3]), (self.apt, 1, [4])])
		self.assertEqual(round(sum(r["amount"] for r in status["rooms"]), 2), saved)

	def test_paid_with_a_cleaning_fee_every_room_is_confirmed_and_nothing_is_asked_again(self):
		# the main room's cleaning fee goes on its bill when it opens, paid from the link's money, and is asked with its
		# total: it was counted twice, the other room waited for the fee and the main room was asked for it again
		from kamra.group_deposit import deposit_state

		frappe.db.set_value("Property", PROP, "cleaning_fee", 40)
		frappe.clear_document_cache("Property", PROP)
		out = self.book_rooms([(self.dbl, 2), (self.apt, 4)])
		folio = self.folio(out["reservation"])
		self.assertEqual(float(folio.payment_link_amount), out["amount_after_tax"])
		self.assertTrue(payments.settle_payment_link(folio.name, folio.payment_link_id, float(folio.payment_link_amount)))
		self.assertEqual(self.statuses(out), {"Confirmed"})
		self.assertEqual([deposit_state(frappe.get_doc("Reservation", r.name))["due"] for r in self.rooms_of(out)],
		                 [0.0, 0.0])

	def test_a_price_that_changed_by_a_cent_books_nothing(self):
		seen = self.seen([(self.dbl, 2), (self.trp, 3)])
		with self.assertRaises(public_api.PriceChanged):
			self.book_rooms([(self.dbl, 2), (self.trp, 3)], seen_total=round(seen - 0.01, 2))
		self.assertFalse(frappe.db.exists("Group Booking", {"property": PROP}))
		self.assertFalse(frappe.db.exists("Reservation", {"property": PROP}))

	def test_a_percent_voucher_off_each_room_as_on_one(self):
		v = frappe.get_doc({"doctype": "Discount Voucher", "property": PROP, "voucher_code": "UTPCT",
		                    "discount_type": "Percent", "value": 15, "max_uses": 5}).insert(ignore_permissions=True)
		one = {r["room_type"]: r for r in public_api.search_stay(PROP, self.ci, self.co, 2, 0, voucher_code="UTPCT")}
		three = {r["room_type"]: r for r in public_api.search_stay(PROP, self.ci, self.co, 3, 0, voucher_code="UTPCT")}
		out = self.book_rooms([(self.dbl, 2), (self.trp, 3)], voucher_code="UTPCT")
		saved = {r.room_type: float(r.amount_after_tax) for r in self.rooms_of(out)}
		self.assertEqual(saved, {self.dbl: round(one[self.dbl]["plans"][0]["amount_after_tax"], 2),
		                         self.trp: round(three[self.trp]["plans"][0]["amount_after_tax"], 2)})
		self.assertEqual(frappe.db.get_value("Discount Voucher", v.name, "times_used"), 1)  # one use

	def test_an_amount_voucher_once_for_the_booking_split_by_price(self):
		v = frappe.get_doc({"doctype": "Discount Voucher", "property": PROP, "voucher_code": "UTFIX",
		                    "discount_type": "Amount", "value": 50, "max_uses": 1}).insert(ignore_permissions=True)
		rooms = [(self.dbl, 2), (self.trp, 3), (self.apt, 4)]
		listed = self.seen(rooms)
		out = self.book_rooms(rooms, voucher_code="UTFIX")
		saved = frappe.get_all("Reservation", filters={"group_booking": out["group_booking"]},
		                       fields=["discount_amount", "voucher_share", "amount_after_tax"])
		self.assertEqual(round(sum(float(r.discount_amount) for r in saved), 2), 50.0)
		self.assertEqual(round(sum(float(r.voucher_share) for r in saved), 2), 50.0)
		self.assertTrue(all(0 < float(r.discount_amount) < 50 for r in saved))
		self.assertEqual(out["amount_after_tax"], round(listed - 50, 2))  # no tax here: 50 off the total
		self.assertEqual(frappe.db.get_value("Discount Voucher", v.name, "times_used"), 1)  # used once, max 1

	def test_the_amount_voucher_split_leaves_the_rounding_to_the_last(self):
		self.assertEqual(public_api._voucher_shares(50, [271.11, 390.54, 660.45]), [10.25, 14.77, 24.98])
		self.assertEqual(round(sum(public_api._voucher_shares(100, [1, 1, 1])), 2), 100.0)


class TestAllOrNothing(WebRoomsCase):
	"""Prueba 2: two at once for the last apartment: one wins, of the other
	there is neither group nor room."""

	def guarded(self, fn):
		"""Run a booking as a request does: what it left unsaved goes with its error."""
		frappe.db.savepoint("ut_request")
		try:
			return fn()
		except Exception:
			frappe.db.rollback(save_point="ut_request")
			raise

	def test_the_second_for_the_last_apartment_leaves_nothing(self):
		rooms = [(self.dbl, 2), (self.apt, 4)]
		seen = self.seen(rooms)
		first = self.guarded(lambda: self.book_rooms(rooms, seen_total=seen))
		with self.assertRaises(InventoryRefused):
			self.guarded(lambda: self.book_rooms(rooms, seen_total=seen, guest_name="UT Second Party",
			                                     phone="919800052402"))
		self.assertEqual(frappe.get_all("Group Booking", {"property": PROP}, pluck="name"), [first["group_booking"]])
		self.assertEqual(len(frappe.get_all("Reservation", {"property": PROP})), 2)

	def test_a_room_refused_at_saving_undoes_the_group_and_the_rooms_before(self):
		# the stock looked enough, but the apartment is taken by the time it is saved: never `skipped`
		rooms = [(self.dbl, 2), (self.trp, 3), (self.apt, 4)]
		seen = self.seen(rooms)
		real = api.create_booking

		def apartment_gone(**kw):
			if kw["room_type"] == self.apt:
				frappe.throw("No room left", InventoryRefused)
			return real(**kw)

		committed = frappe.local.db.commit.call_count
		with patch.object(api, "create_booking", side_effect=apartment_gone), \
				self.assertRaises(InventoryRefused):
			self.guarded(lambda: self.book_rooms(rooms, seen_total=seen))
		self.assertEqual(frappe.local.db.commit.call_count, committed)  # nothing was kept on the way
		self.assertFalse(frappe.db.exists("Group Booking", {"property": PROP}))
		self.assertFalse(frappe.db.exists("Reservation", {"property": PROP}))

	def test_more_than_twenty_people_are_the_propertys(self):
		with self.assertRaises(frappe.ValidationError):
			public_api.search_rooms(PROP, self.ci, self.co, 21)
		with self.assertRaises(frappe.ValidationError):
			self.book_rooms([(self.apt, 5)] * 4 + [(self.dbl, 1)], seen_total=1)
		self.assertFalse(frappe.db.exists("Reservation", {"property": PROP}))


class TestTheRoomsGoWithTheMainRoom(WebRoomsCase):
	"""Prueba 3: the hold ended unpaid, all released; a payment the gateway is
	reviewing or already has, none; paid, all confirmed."""

	def setUp(self):
		super().setUp()
		self.out = self.book_rooms([(self.dbl, 2), (self.trp, 3), (self.apt, 4)])

	def end_hold(self, minutes: int = -1):
		for r in self.rooms_of(self.out):
			frappe.db.set_value("Reservation", r.name, "hold_expires_on",
			                    add_to_date(now_datetime(), minutes=minutes))

	def test_ended_unpaid_every_room_is_released(self):
		self.end_hold()
		expire_holds()
		self.assertEqual(self.statuses(self.out), {"Cancelled"})
		self.assertEqual(frappe.db.get_value("Group Booking", self.out["group_booking"], "status"), "Cancelled")
		self.assertIs(public_api.booking_status(self.out["status_token"])["expired"], True)

	def test_a_payment_in_review_keeps_every_room_while_the_hold_lasts(self):
		self.end_hold(5)  # about to end: the gateway is asked
		pending = {"state": "pending", "since": now_datetime()}
		with patch.object(payments, "unsettled_payment", return_value=pending) as asked:
			expire_holds()
		self.assertEqual(self.statuses(self.out), {"Pending Payment"})
		ours = {r.name for r in self.rooms_of(self.out)}  # the site may hold other bookings
		self.assertEqual({c.args[0] for c in asked.call_args_list} & ours, {self.out["reservation"]})  # its main room's

	def test_in_review_past_the_end_they_go_together_as_one_room_does(self):
		# a payment in review past the hold is refused by the gateway: released, all of them at once
		self.end_hold()
		pending = {"state": "pending", "since": now_datetime()}
		with patch.object(payments, "unsettled_payment", return_value=pending):
			expire_holds()
		self.assertEqual(self.statuses(self.out), {"Cancelled"})
		self.assertTrue(frappe.db.get_value("Reservation", self.out["reservation"], "payment_review_since"))

	def test_money_the_gateway_has_keeps_every_room_past_the_end(self):
		self.end_hold()

		def gateway(name, *_a, **_k):  # the link, and so the money, is the main room's only
			return {"state": "paid" if name == self.out["reservation"] else "none", "since": None}

		with patch.object(payments, "unsettled_payment", side_effect=gateway):
			expire_holds()
		self.assertEqual(self.statuses(self.out), {"Pending Payment"})

	def test_paid_every_room_is_confirmed(self):
		folio = self.folio(self.out["reservation"])
		self.assertTrue(payments.settle_payment_link(folio.name, folio.payment_link_id,
		                                             float(folio.payment_link_amount)))
		self.assertEqual(self.statuses(self.out), {"Confirmed"})
		status = public_api.booking_status(self.out["status_token"])
		self.assertEqual(status["advance_paid"], self.out["amount_after_tax"])
		self.assertEqual(status["balance_at_hotel"], 0.0)
		self.end_hold()
		expire_holds()
		self.assertEqual(self.statuses(self.out), {"Confirmed"})

	def test_the_main_room_cancelled_hands_over_and_only_its_own_price_is_given_back(self):
		from kamra.group_money import in_the_end

		folio = self.folio(self.out["reservation"])
		payments.settle_payment_link(folio.name, folio.payment_link_id, float(folio.payment_link_amount))
		main, group = self.out["reservation"], self.out["group_booking"]
		rooms = {r.name: r for r in self.rooms_of(self.out)}
		api.group_cancel(group, reservations=json.dumps([main]))
		others = [n for n in rooms if n != main]
		new = frappe.db.get_value("Group Booking", group, "master_reservation")
		self.assertIn(new, others)
		bill = frappe.db.get_value("Folio", {"group_booking": group, "folio_type": "Group"},
		                           ["reservation", "payments_total"], as_dict=True)
		self.assertEqual(bill.reservation, new)  # the money of the others, on the bill of the new main room
		self.assertAlmostEqual(float(bill.payments_total), sum(float(rooms[n].amount_after_tax) for n in others), 2)
		# outside the policy's fee: its own price is to be given back, not the whole payment
		over = in_the_end(group).over()
		self.assertEqual([(n, round(x, 2)) for n, _f, x in over], [(main, float(rooms[main].amount_after_tax))])
		self.assertEqual({r.status for n, r in self.statuses_of(others).items()}, {"Confirmed"})

	def test_the_advance_goes_with_the_main_room_and_nothing_is_asked_again(self):
		# HR-534: the main room's advance_paid counts what it paid for every room; the room that takes over gets
		# what it paid for those that stand, the cancelled one keeps its own (to give back)
		folio = self.folio(self.out["reservation"])
		payments.settle_payment_link(folio.name, folio.payment_link_id, float(folio.payment_link_amount))
		main, group = self.out["reservation"], self.out["group_booking"]
		price = {r.name: float(r.amount_after_tax) for r in self.rooms_of(self.out)}
		paid = lambda n: float(frappe.db.get_value("Reservation", n, "advance_paid"))  # noqa: E731
		api.group_cancel(group, reservations=json.dumps([main]))
		new = frappe.db.get_value("Group Booking", group, "master_reservation")
		standing = round(sum(x for n, x in price.items() if n != main), 2)
		self.assertEqual((paid(main), paid(new)), (price[main], standing))
		status = public_api.booking_status(self.out["status_token"])
		self.assertEqual((status["amount_after_tax"], status["advance_paid"], status["balance_at_hotel"]),
		                 (standing, standing, 0.0))
		self.assertEqual(public_api._deposit_left(frappe.get_doc("Reservation", new)), 0.0)
		self.assertEqual(api.stay_due(new), 0.0)
		# the room that took over cancelled too: the last one carries its own, the one before keeps its own
		api.group_cancel(group, reservations=json.dumps([new]))
		last = frappe.db.get_value("Group Booking", group, "master_reservation")
		self.assertNotIn(last, (main, new))
		self.assertEqual((paid(main), paid(new), paid(last)), (price[main], price[new], price[last]))
		status = public_api.booking_status(self.out["status_token"])
		self.assertEqual((status["advance_paid"], status["balance_at_hotel"]), (price[last], 0.0))
		self.assertEqual(api.stay_due(last), 0.0)
		self.assertEqual(frappe.db.get_value("Group Booking", group, "status"), "Confirmed")

	def test_the_last_room_cancelled_one_by_one_cancels_the_group(self):
		# HR-534: as group_cancel does, also when the desk cancels each room from its own page
		folio = self.folio(self.out["reservation"])
		payments.settle_payment_link(folio.name, folio.payment_link_id, float(folio.payment_link_amount))
		group = self.out["group_booking"]
		names = [r.name for r in self.rooms_of(self.out)]
		for name in names[:-1]:
			api.cancel_reservation(name)
		self.assertEqual(frappe.db.get_value("Group Booking", group, "status"), "Confirmed")
		api.cancel_reservation(names[-1])
		self.assertEqual(frappe.db.get_value("Group Booking", group, "status"), "Cancelled")

	def test_a_room_that_did_not_come_keeps_the_group(self):
		# HR-534 (revisión): a No Show has stood, as for reservation_state: the others cancelled, the group stands
		folio = self.folio(self.out["reservation"])
		payments.settle_payment_link(folio.name, folio.payment_link_id, float(folio.payment_link_amount))
		group = self.out["group_booking"]
		names = [r.name for r in self.rooms_of(self.out)]
		frappe.db.set_value("Reservation", names[0], "status", "No Show")
		for name in names[1:]:
			api.cancel_reservation(name)
		self.assertEqual(frappe.db.get_value("Group Booking", group, "status"), "Confirmed")

	def test_a_main_room_that_paid_only_its_own_keeps_it_and_the_others_still_owe(self):
		# HR-534 (revisión): its main room pays none of the others (the desk put web bookings in one
		# group): cancelled, it keeps its own money, letter and credit note, and the rooms waiting for
		# their payment are still asked for all of theirs
		from kamra.channel_payments import guests_advance
		main, group = self.out["reservation"], self.out["group_booking"]
		frappe.db.set_value("Group Booking", group, "master_pays", "Nothing (guest pays unless rules say so)")
		price = {r.name: float(r.amount_after_tax) for r in self.rooms_of(self.out)}
		others = [n for n in price if n != main]
		paid = lambda n: float(frappe.db.get_value("Reservation", n, "advance_paid"))  # noqa: E731
		api.add_folio_payment(self.folio(main).name, "Card", price[main], kind="Advance")
		if frappe.db.get_value("Reservation", main, "status") != "Confirmed":
			frappe.db.set_value("Reservation", main, "status", "Confirmed")
		self.assertEqual(paid(main), price[main])
		self.assertEqual(self.statuses_of(others).keys(), set(others))
		self.assertEqual({r.status for r in self.statuses_of(others).values()}, {"Pending Payment"})
		out = api.cancel_reservation(main, waive_fee=1, issue_credit_note=1)
		self.assertEqual(paid(main), price[main])
		self.assertEqual([paid(n) for n in others], [0.0] * len(others))
		self.assertEqual({r.status for r in self.statuses_of(others).values()}, {"Pending Payment"})
		voucher = frappe.db.get_value("Discount Voucher", {"voucher_code": out["credit_note_voucher"]}, "value")
		self.assertEqual(float(voucher), price[main])
		self.assertEqual(guests_advance(frappe.get_doc("Reservation", main))["paid"], price[main])

	def test_the_main_room_that_took_over_gets_no_credit_note_on_top_of_its_money_back(self):
		# HR-534 (revisión): its money is on the group's bill, given back from there (over): no note too
		from kamra.group_money import in_the_end
		folio = self.folio(self.out["reservation"])
		payments.settle_payment_link(folio.name, folio.payment_link_id, float(folio.payment_link_amount))
		main, group = self.out["reservation"], self.out["group_booking"]
		price = {r.name: float(r.amount_after_tax) for r in self.rooms_of(self.out)}
		api.group_cancel(group, reservations=json.dumps([main]))
		new = frappe.db.get_value("Group Booking", group, "master_reservation")
		out = api.cancel_reservation(new, waive_fee=1, issue_credit_note=1)
		self.assertIsNone(out["credit_note_voucher"])
		bill = frappe.db.get_value("Folio", {"group_booking": group, "folio_type": "Group"}, "name")
		back = {getattr(f, "name", f): round(x, 2) for _n, f, x in in_the_end(group).over()}
		self.assertEqual(back.get(bill), price[new])  # once, from the group's bill

	def statuses_of(self, names: list) -> dict:
		return {r.name: r for r in frappe.get_all("Reservation", filters={"name": ("in", names)}, fields=["name", "status"])}


class TestPricedBeforeSaved(WebRoomsCase):
	"""Prueba 5: the last double and a triple for two: the triple at its normal
	price (full_price_while_smaller_free), whatever the order; and `replaces` gives back all of it."""

	def test_the_triple_keeps_its_price_with_the_last_double_in_the_same_booking(self):
		types = self.search(4)
		full = types[self.trp]["by_guests"]["3"]["amount"]
		self.assertEqual(types[self.trp]["by_guests"]["2"], {"amount": full, "priced_guests": 3, "advance_due": full})
		for rooms in ([(self.dbl, 2), (self.trp, 2)], [(self.trp, 2), (self.dbl, 2)]):
			out = self.book_rooms(rooms)
			saved = {r.room_type: float(r.amount_after_tax) for r in self.rooms_of(out)}
			self.assertEqual(saved[self.trp], full)
			self.assertEqual(saved[self.dbl], types[self.dbl]["by_guests"]["2"]["amount"])
			replace_hold(out["reservation"])  # the next order books again with the rooms given back
			self.assertEqual(self.statuses(out), {"Cancelled"})

	def test_replaces_gives_back_the_whole_booking(self):
		first = self.book_rooms([(self.dbl, 2), (self.apt, 4)])
		# with their own rooms held, the last double and apartment are still theirs to see
		mine = {t["room_type"]: t for t in public_api.search_rooms(
			PROP, self.ci, self.co, 6, held_token=first["status_token"])["types"]}
		self.assertEqual((mine[self.dbl]["free"], mine[self.apt]["free"]), (1, 1))
		self.assertEqual((self.search(6)[self.dbl]["free"], self.search(6)[self.apt]["free"]), (0, 0))
		second = self.book_rooms([(self.dbl, 2), (self.apt, 3)], replaces=first["status_token"],
		                         seen_total=round(mine[self.dbl]["by_guests"]["2"]["amount"]
		                                          + mine[self.apt]["by_guests"]["3"]["amount"], 2))
		self.assertEqual(self.statuses(first), {"Cancelled"})
		self.assertEqual(self.statuses(second), {"Pending Payment"})
		self.assertEqual(frappe.db.get_value("Group Booking", first["group_booking"], "status"), "Cancelled")

	def test_one_room_booked_in_place_of_several_gives_back_all_of_them(self):
		first = self.book_rooms([(self.dbl, 2), (self.apt, 4)])
		one = public_api.book(property=PROP, room_type=self.apt, check_in_date=self.ci, check_out_date=self.co,
		                      guest_name="UT Web Party", phone=PHONE, adults=5, replaces=first["status_token"])
		self.assertEqual(self.statuses(first), {"Cancelled"})
		self.assertEqual(frappe.db.get_value("Reservation", one["reservation"], "status"), "Pending Payment")


class TestOneRoomAsSearchStay(WebRoomsCase):
	"""For ONE room, search_rooms gives, to the cent, what search_stay gives
	today: every type and party, with and without a voucher."""

	def test_every_type_and_party_as_search_stay(self):
		frappe.get_doc({"doctype": "Discount Voucher", "property": PROP, "voucher_code": "UTSAME",
		                "discount_type": "Percent", "value": 12.5, "max_uses": 0}).insert(ignore_permissions=True)
		compared = 0
		for code in ("", "UTSAME"):
			rooms = public_api.search_rooms(PROP, self.ci, self.co, 5, voucher_code=code)
			self.assertEqual(rooms["voucher"], {"code": "UTSAME", "kind": "percent", "value": 12.5} if code else None)
			for t in rooms["types"]:
				self.assertEqual(sorted(t["by_guests"], key=int), [str(n) for n in range(1, t["sleeps"] + 1)])
				for party, price in t["by_guests"].items():
					row = next(r for r in public_api.search_stay(PROP, self.ci, self.co, int(party), 0,
					                                             voucher_code=code or None)
					           if r["room_type"] == t["room_type"])
					plan = row["plans"][0]
					stay = plan.get("list_amount", plan["amount_after_tax"])
					self.assertEqual(price["amount"], round(stay, 2), (t["room_type"], party, code))
					self.assertEqual(price["priced_guests"], row["quote"]["priced_guests"])
					self.assertEqual(t["late_cancel_days"], row["quote"]["late_cancel_days"])
					self.assertEqual(t["free"], row["rooms_left"])
					compared += 1
		self.assertEqual(compared, 2 * (2 + 3 + 5))



class TestTheLinkFollowsTheStandingMainRoom(WebRoomsCase):
	"""HR-524e: the property cancels the main room the guest's link was made for;
	the link shows the booking that stands, not a cancelled one."""

	def test_the_old_link_answers_as_the_main_room_that_stands_until_none_does(self):
		out = self.book_rooms([(self.dbl, 2), (self.trp, 3)])
		folio = self.folio(out["reservation"])
		payments.settle_payment_link(folio.name, folio.payment_link_id, float(folio.payment_link_amount))
		main, group = out["reservation"], out["group_booking"]
		api.group_cancel(group, reservations=json.dumps([main]))
		other = frappe.get_doc("Reservation", frappe.db.get_value("Group Booking", group, "master_reservation"))
		self.assertNotEqual(other.name, main)

		status = public_api.booking_status(out["status_token"])
		self.assertEqual((status["reservation"], status["status"]), (other.name, "Confirmed"))
		self.assertEqual([(r["room_type"], r["count"], r["amount"]) for r in status["rooms"]],
		                 [(self.trp, 1, float(other.amount_after_tax))])
		self.assertEqual((status["amount_after_tax"], status["advance_due"]),
		                 (float(other.amount_after_tax), float(other.advance_due)))
		self.assertEqual(status["group_booking"], group)

		api.group_cancel(group, reservations=json.dumps([other.name]))
		status = public_api.booking_status(out["status_token"])
		self.assertEqual((status["reservation"], status["status"]), (main, "Cancelled"))


	def test_another_guests_booking_put_in_the_group_is_never_shown(self):
		# the property puts two guests' web bookings in one group, and the main room passes to the other guest's
		def one(name: str, phone: str, email: str) -> dict:
			return public_api.book(PROP, self.dbl if name.endswith("A") else self.trp, self.ci, self.co, name, phone,
			                       email=email, adults=1)

		a = one("UT Web Guest A", "919800052402", "web-guest-a@example.com")
		b = one("UT Web Guest B", "919800052403", "web-guest-b@example.com")
		guests = {r: frappe.db.get_value("Reservation", r, "guest") for r in (a["reservation"], b["reservation"])}
		self.assertEqual(len(set(guests.values())), 2)
		group = frappe.get_doc({"doctype": "Group Booking", "property": PROP, "group_name": "UT Two Guests",
		                        "check_in_date": self.ci, "check_out_date": self.co,
		                        "status": "Confirmed"}).insert(ignore_permissions=True)
		for r in guests:
			frappe.db.set_value("Reservation", r, "group_booking", group.name)
		frappe.db.set_value("Reservation", a["reservation"], "status", "Cancelled")
		group.db_set("master_reservation", b["reservation"])

		status = public_api.booking_status(a["status_token"])
		self.assertEqual((status["reservation"], status["status"]), (a["reservation"], "Cancelled"))
		self.assertNotIn("rooms", status)
		self.assertEqual(status["amount_after_tax"], float(frappe.db.get_value(
			"Reservation", a["reservation"], "amount_after_tax")))


class TestBookRoomsCountsRoomsOnBooksLimit(WebRoomsCase):
	"""HR-524e: one limit per address for book and book_rooms, of rooms: twenty
	an hour. book counts one; book_rooms, the rooms it asks for."""

	def setUp(self):
		super().setUp()
		for n in range(1, 21):
			make_room(PROP, self.dbl, f"D{n + 1}")
		frappe.clear_document_cache("Room Type", self.dbl)
		self.ip = "203.0.113.52"
		self.addCleanup(self.no_request)

	def no_request(self):
		for name in ("request", "request_ip"):
			if hasattr(frappe.local, name):
				delattr(frappe.local, name)

	def from_address(self, ip: str):
		from frappe.utils import get_url
		from werkzeug.test import EnvironBuilder

		# a web request from `ip`: the limit counts HTTP requests only
		request = EnvironBuilder(method="POST", base_url=get_url(), path="/api/method/kamra.public_api.book",
		                         environ_base={"REMOTE_ADDR": ip}).get_request()
		frappe.local.request, frappe.local.request_ip = request, ip
		key = frappe.cache.make_key(f"rl:{public_api.BOOK_LIMIT_COUNTER}:{ip}") + b":3600"
		frappe.cache.delete(key)
		self.addCleanup(frappe.cache.delete, key)
		return key

	def book_one(self, room_type: str, n: int) -> dict:
		return public_api.book(PROP, room_type, self.ci, self.co, f"UT Web One {n}", PHONE, adults=1)

	def test_fifteen_rooms_and_five_bookings_fill_it_and_another_address_still_books(self):
		seen = self.seen([(self.dbl, 1)] * 15)
		key = self.from_address(self.ip)
		self.assertEqual(len(self.rooms_of(self.book_rooms([(self.dbl, 1)] * 15, seen_total=seen))), 15)
		self.assertEqual(int(frappe.cache.get(key)), 15)
		for n in range(5):
			self.assertTrue(self.book_one(self.dbl, n)["reservation"])
		self.assertEqual(int(frappe.cache.get(key)), 20)
		before = frappe.db.count("Reservation", {"property": PROP})
		with self.assertRaises(frappe.RateLimitExceededError):
			self.book_one(self.dbl, 5)
		with self.assertRaises(frappe.RateLimitExceededError):
			self.book_rooms([(self.dbl, 1), (self.trp, 1)], seen_total=1)
		self.assertEqual(frappe.db.count("Reservation", {"property": PROP}), before)

		self.from_address("203.0.113.53")
		self.assertTrue(self.book_one(self.trp, 6)["reservation"])

	def test_a_party_of_twenty_in_one_request_still_fits(self):
		seen = self.seen([(self.dbl, 1)] * 20)
		self.from_address(self.ip)
		self.assertEqual(len(self.rooms_of(self.book_rooms([(self.dbl, 1)] * 20, seen_total=seen))), 20)


class TestAGroupGivesBackOnlyWhatIsOver(WebRoomsCase):
	"""HR-547: a web booking of two rooms, paid with its one link on the main room's bill; the
	property cancels the other room without a fee. The card and «Hoy» say the cancelled room's
	price is due back; the bill proposes that, not all the link paid, and the server gives back
	no more: the main room, still booked, pays its own with the rest. With the main room
	cancelled instead, its bill gives back as before (HR-524e moves the others' money)."""

	def setUp(self):
		super().setUp()
		out = self.book_rooms([(self.dbl, 2), (self.trp, 3)])
		self.main, self.group = out["reservation"], out["group_booking"]
		self.other = next(r.name for r in self.rooms_of(out) if r.name != self.main)
		link = self.folio(self.main)
		self.bill, self.paid = link.name, float(link.payment_link_amount)
		payments.settle_payment_link(self.bill, link.payment_link_id, self.paid, reference="pay_547")
		self.provider = MagicMock()
		self.provider.refund.return_value = {"status": "approved"}
		for p in (patch("kamra.payments._settings", return_value=frappe._dict(gateway="Razorpay", property=PROP)),
		          patch("kamra.localization._provider", return_value=self.provider)):
			p.start()
			self.addCleanup(p.stop)

	def told(self, name):
		res = frappe.db.get_value("Reservation", name, ["name", "property", "status", "ota_collect", "channel",
		                                                 "ota_charge_from", "ota_free_cancel_until"], as_dict=True)
		return channel_payments.collection(res, api._stay_balance(name))

	def row(self):
		return next(p.name for p in frappe.get_doc("Folio", self.bill).payments if p.reference == "pay_547")

	def test_the_bill_proposes_and_gives_back_what_the_card_says(self):
		api.group_cancel(self.group, reservations=json.dumps([self.other]), waive_fee=1)
		over = float(frappe.db.get_value("Reservation", self.other, "amount_after_tax"))
		told = self.told(self.main)
		self.assertEqual((told["state"], told["refund"]), ("refund_due", over))
		view = api.folio_invoice(self.bill)
		self.assertEqual(view["at_checkout"]["credit"], over)  # «Reembolsar dinero»
		self.assertEqual([p["left"] for p in payments.gateway_refunds(self.bill)["payments"]], [over])  # «Reembolso»
		# the server lets go no more, by the gateway or at the desk
		with self.assertRaisesRegex(frappe.ValidationError, "rooms of the group that are still booked"):
			payments.refund_via_gateway(self.bill, "pay_547", self.paid, "Room cancelled")
		with self.assertRaisesRegex(frappe.ValidationError, "rooms of the group that are still booked"):
			api.refund_folio_payment(self.bill, round(over + 0.01, 2), "Bank Transfer", "Room cancelled",
			                         payment_row=self.row())
		self.provider.refund.assert_not_called()
		self.assertEqual(payments.refund_via_gateway(self.bill, "pay_547", over, "Room cancelled")["status"], "approved")
		self.assertEqual(self.provider.refund.call_args.kwargs["amount"], over)
		# given back at the desk: nothing is over, nothing more goes
		api.refund_folio_payment(self.bill, over, "Bank Transfer", "Room cancelled", payment_row=self.row())
		self.assertIsNone(self.told(self.main))  # nothing due back, nothing to collect: the card says none
		with self.assertRaisesRegex(frappe.ValidationError, "rooms of the group that are still booked"):
			api.refund_folio_payment(self.bill, 1, "Bank Transfer", "Room cancelled", payment_row=self.row())

	def test_the_main_room_cancelled_gives_back_as_before(self):
		api.group_cancel(self.group, reservations=json.dumps([self.main]), waive_fee=1)
		told = self.told(self.main)
		self.assertEqual(told["refund"], float(frappe.db.get_value("Reservation", self.main, "amount_after_tax")))
		# its bill keeps its own price and says it by its balance, as before
		self.assertIsNone(api.folio_invoice(self.bill)["at_checkout"])
		self.assertEqual(-float(frappe.db.get_value("Folio", self.bill, "balance")), told["refund"])
		api.refund_folio_payment(self.bill, told["refund"], "Bank Transfer", "Room cancelled", payment_row=self.row())
		self.assertIsNone(self.told(self.main))

	def test_the_main_room_cancelled_gives_back_by_the_gateway_only_what_its_bill_has_over(self):
		"""HR-551: the other room's part went to the group's bill (no refund_of): the gateway is asked no
		more than the bill has over, as at the desk; then nothing more."""
		api.group_cancel(self.group, reservations=json.dumps([self.main]), waive_fee=1)
		over = -float(frappe.db.get_value("Folio", self.bill, "balance"))
		self.assertEqual(over, self.told(self.main)["refund"])
		self.assertLess(over, self.paid - 1)  # the other room's price stays paid on the group's bill
		self.assertEqual([p["left"] for p in payments.gateway_refunds(self.bill)["payments"]], [over])  # «Reembolso»
		with self.assertRaisesRegex(frappe.ValidationError, "is due back to the guest - can't refund more"):
			payments.refund_via_gateway(self.bill, "pay_547", self.paid, "Room cancelled")
		self.provider.refund.assert_not_called()
		self.assertEqual(payments.refund_via_gateway(self.bill, "pay_547", over, "Room cancelled")["status"], "approved")
		self.assertEqual(self.provider.refund.call_args.kwargs["amount"], over)
		# the gateway's notice posts it: nothing is over, nothing more is offered or let go
		payments.record_gateway_refund(self.bill, payments.gateway_refund_reference("refund", "pay_547", "r551"),
		                               over, "Payment Link", "Room cancelled")
		self.assertEqual(payments.gateway_refunds(self.bill)["payments"], [])
		with self.assertRaisesRegex(frappe.ValidationError, "nothing is due back to refund"):
			payments.refund_via_gateway(self.bill, "pay_547", 1, "Room cancelled")


class TestAdvanceOfEachRoom(WebRoomsCase):
	"""search_rooms says what each room asks online now (advance_due), the
	figure book_rooms then asks of it: the page adds those up, not the total."""

	def policy(self, **values):
		frappe.db.set_value("Property", PROP, values)
		frappe.clear_document_cache("Property", PROP)

	def asked(self, rooms: list[tuple[str, int]]) -> tuple[list, dict]:
		types = self.search(sum(g for _rt, g in rooms))
		return [types[rt]["by_guests"][str(g)] for rt, g in rooms], self.book_rooms(rooms)

	def test_full_online_asks_the_whole_price_of_each_room(self):
		shown, out = self.asked([(self.dbl, 2), (self.apt, 2)])
		self.assertEqual([x["advance_due"] for x in shown], [x["amount"] for x in shown])
		self.assertEqual(out["advance_due"], round(sum(x["amount"] for x in shown), 2))

	def test_an_advance_percent_is_asked_of_each_room_as_book_rooms_asks_it(self):
		self.policy(booking_payment_mode="Advance percent", advance_percent=30)
		shown, out = self.asked([(self.dbl, 2), (self.apt, 2)])
		saved = {r.room_type: float(r.advance_due) for r in frappe.get_all(
			"Reservation", filters={"group_booking": out["group_booking"]}, fields=["room_type", "advance_due"])}
		self.assertEqual([x["advance_due"] for x in shown], [saved[self.dbl], saved[self.apt]])
		self.assertEqual(shown[0]["advance_due"], round(shown[0]["amount"] * 0.3, 2))
		self.assertEqual(out["advance_due"], round(sum(x["advance_due"] for x in shown), 2))
		self.assertLess(out["advance_due"], round(sum(x["amount"] for x in shown), 2))

	def test_pay_at_the_hotel_asks_nothing_now(self):
		self.policy(booking_payment_mode="Pay at hotel")
		shown = self.search(2)[self.dbl]["by_guests"]["2"]
		self.assertEqual(shown["advance_due"], 0)


class TestWhatIsQuotedIsCharged(WebRoomsCase):
	"""68-K2 (L67-p2-3): the web charges what it quotes for several rooms, the
	cleaning fee of each one too, by the card form (_deposit_left) or on the
	gateway's page (the link book_rooms made); each room then stands Confirmed,
	owes only what the booking says is left at the hotel, and nobody is given
	anything back, before and once they arrive. One room, as before."""

	def policy(self, **values):
		frappe.db.set_value("Property", PROP, values)
		frappe.clear_document_cache("Property", PROP)

	def paid(self, rooms: list[tuple[str, int]], via: str = "card") -> tuple[dict, float]:
		"""Book from the quote and pay: by the card in the web, what it takes (_deposit_left) on
		the link the page asks for (booking_payment_link); or on the gateway's page, the link
		book_rooms made. (book_rooms' answer, what was charged)."""
		shown = [self.search(sum(g for _rt, g in rooms))[rt]["by_guests"][str(g)] for rt, g in rooms]
		out = self.book_rooms(rooms)
		quoted = round(sum(x["advance_due"] for x in shown), 2)
		self.assertEqual(round(sum(x["amount"] for x in shown), 2), out["amount_after_tax"])
		self.assertEqual(out["advance_due"], quoted)
		if via == "card":
			left = public_api._deposit_left(frappe.get_doc("Reservation", out["reservation"]))
			self.assertEqual(left, quoted)  # what the card takes is what was quoted
			public_api.booking_payment_link(out["status_token"])
		folio = self.folio(out["reservation"])
		charged = float(folio.payment_link_amount)
		self.assertEqual(charged, quoted)
		self.assertTrue(payments.settle_payment_link(folio.name, folio.payment_link_id, charged))
		return out, charged

	def assert_as_the_booking_says(self, out: dict, charged: float):
		from kamra.group_deposit import deposit_state
		from kamra.group_money import in_the_end

		rooms = self.rooms_of(out)
		self.assertEqual({r.status for r in rooms}, {"Confirmed"})  # none «Pendiente de pago»
		status = public_api.booking_status(out["status_token"])
		self.assertEqual((status["amount_after_tax"], status["advance_paid"]), (out["amount_after_tax"], charged))
		at_hotel = round(out["amount_after_tax"] - charged, 2)
		self.assertEqual(status["balance_at_hotel"], at_hotel)
		self.assertEqual(round(sum(api.stay_due(r.name) for r in rooms), 2), at_hotel)
		for r in rooms:
			# what each other room cost is paid, or still to pay (the main room's due holds the others')
			if r.name == out["reservation"]:
				continue
			account = api.stay_account(r.name)
			self.assertEqual(round(account["paid"] + account["due"] + account.get("covered", 0.0), 2),
			                 account["total"], r.name)
		if not at_hotel:
			self.assertEqual([deposit_state(frappe.get_doc("Reservation", r.name))["due"] for r in rooms],
			                 [0.0] * len(rooms))
		self.assertEqual(in_the_end(out["group_booking"]).over(), [])  # nothing to give back
		self.assertEqual(public_api._deposit_left(frappe.get_doc("Reservation", out["reservation"])), 0.0)

	def arrive(self, out: dict, main_first: bool = True):
		"""Every room checks in on its day, the main room first or last, and the night audit
		posts their first night: then the group's money goes where it belongs (group_money.settle)."""
		from kamra.folio import post_room_night

		frappe.db.set_value("Property", PROP, "business_date", self.ci)
		frappe.clear_document_cache("Property", PROP)
		self.at(self.ci, "kamra.folio", "kamra.business_date", "kamra.ledger", "kamra.checkin", "kamra.api", "kamra.books")
		rooms = self.rooms_of(out)
		rooms.sort(key=lambda r: (r.name != out["reservation"]) == main_first)
		for r in rooms:
			api.check_in(r.name, room=frappe.db.get_value("Room", {"property": PROP, "room_type": r.room_type}, "name"))
		for r in rooms:
			post_room_night(frappe.get_doc("Reservation", r.name), self.ci)
		return rooms

	def assert_in_house_as_the_booking_says(self, out: dict, charged: float):
		from kamra.group_money import in_the_end

		at_hotel = round(out["amount_after_tax"] - charged, 2)
		rooms = self.rooms_of(out)
		self.assertEqual({r.status for r in rooms}, {"Checked In"})
		self.assertEqual(round(sum(api.stay_due(r.name) for r in rooms), 2), at_hotel)
		self.assertEqual(in_the_end(out["group_booking"]).over(), [])
		if not at_hotel:  # and the bill of each one, as it stands now
			for r in rooms:
				folio = frappe.db.get_value("Folio", {"reservation": r.name, "folio_type": "Guest"}, "balance")
				self.assertLessEqual(float(folio or 0), 0.005, r.name)

	def test_two_rooms_with_the_cleaning_fee_charge_both_fees(self):
		self.policy(cleaning_fee=40)
		out, charged = self.paid([(self.dbl, 2), (self.apt, 4)])
		saved = round(sum(float(r.amount_after_tax) for r in self.rooms_of(out)), 2)
		self.assertEqual(charged, saved)  # each room's total holds its own fee
		self.assert_as_the_booking_says(out, charged)

	def test_two_rooms_with_the_cleaning_fee_on_the_gateways_page(self):
		self.policy(cleaning_fee=40)
		out, charged = self.paid([(self.dbl, 2), (self.apt, 4)], via="page")
		self.assert_as_the_booking_says(out, charged)

	def test_three_rooms_with_the_cleaning_fee(self):
		self.policy(cleaning_fee=40)
		for via in ("card", "page"):
			with self.subTest(via=via):
				frappe.db.savepoint("web_rooms_each")
				out, charged = self.paid([(self.dbl, 2), (self.trp, 3), (self.apt, 4)], via=via)
				self.assertEqual(charged, out["amount_after_tax"])
				self.assert_as_the_booking_says(out, charged)
				frappe.db.rollback(save_point="web_rooms_each")

	def test_with_the_cleaning_fee_each_bill_is_paid_once_they_arrive(self):
		self.policy(cleaning_fee=40)
		for main_first in (True, False):
			for via in ("card", "page"):
				with self.subTest(main_first=main_first, via=via):
					frappe.db.savepoint("web_rooms_each")
					out, charged = self.paid([(self.dbl, 2), (self.apt, 4)], via=via)
					self.arrive(out, main_first)
					self.assert_in_house_as_the_booking_says(out, charged)
					frappe.db.rollback(save_point="web_rooms_each")

	def test_two_rooms_without_the_cleaning_fee_as_before(self):
		for via in ("card", "page"):
			with self.subTest(via=via):
				frappe.db.savepoint("web_rooms_each")
				out, charged = self.paid([(self.dbl, 2), (self.apt, 4)], via=via)
				self.assertEqual(charged, round(sum(float(r.amount_after_tax) for r in self.rooms_of(out)), 2))
				self.assert_as_the_booking_says(out, charged)
				frappe.db.rollback(save_point="web_rooms_each")

	def test_an_advance_beyond_the_main_rooms_part_with_the_cleaning_fee(self):
		# 99 %: more than the group's nights and the main room's fee
		self.policy(booking_payment_mode="Advance percent", advance_percent=99, cleaning_fee=40)
		out, charged = self.paid([(self.dbl, 2), (self.apt, 4)])
		self.assertLess(charged, out["amount_after_tax"])
		self.assert_as_the_booking_says(out, charged)

	def test_a_small_advance_with_the_cleaning_fee(self):
		self.policy(booking_payment_mode="Advance percent", advance_percent=30, cleaning_fee=40)
		out, charged = self.paid([(self.dbl, 2), (self.apt, 4)])
		self.assert_as_the_booking_says(out, charged)

	def test_an_advance_without_the_cleaning_fee(self):
		self.policy(booking_payment_mode="Advance percent", advance_percent=30)
		out, charged = self.paid([(self.dbl, 2), (self.apt, 4)])
		self.assert_as_the_booking_says(out, charged)

	def test_one_room_with_the_cleaning_fee_as_before(self):
		self.policy(cleaning_fee=40)
		shown = self.search(2)[self.dbl]["by_guests"]["2"]
		out = public_api.book(PROP, self.dbl, self.ci, self.co, "UT Web One", PHONE, email="web-one@example.com", adults=2)
		res = frappe.get_doc("Reservation", out["reservation"])
		self.assertEqual(public_api._deposit_left(res), shown["advance_due"])
		self.assertEqual(public_api._deposit_left(res), api.stay_due(res.name))

	def test_one_room_with_a_pet_as_before(self):
		# book_rooms and search_rooms take no pets: only a booking of one room (book) brings one from the web
		from kamra.folio import _pet_charge

		for basis in ("Per stay", "Per night"):
			for cleaning in (0, 40):
				with self.subTest(basis=basis, cleaning=cleaning):
					frappe.db.savepoint("web_rooms_each")
					self.policy(pets_allowed=1, pet_charge=15, pet_charge_basis=basis, cleaning_fee=cleaning)
					shown = self.search(2)[self.dbl]["by_guests"]["2"]
					out = public_api.book(PROP, self.dbl, self.ci, self.co, "UT Web Pet", PHONE, email="web-pet@example.com",
					                      adults=2, pets=1)
					res = frappe.get_doc("Reservation", out["reservation"])
					amount, tax = _pet_charge(res)
					self.assertEqual(amount, 15 * (3 if basis == "Per night" else 1))
					pet = round(amount * (1 + tax / 100), 2)
					self.assertEqual(round(float(res.advance_due), 2), round(shown["advance_due"] + pet, 2))
					self.assertEqual(public_api._deposit_left(res), round(float(res.advance_due), 2))
					self.assertEqual(public_api._deposit_left(res), api.stay_due(res.name))
					folio = self.folio(res.name)
					self.assertTrue(payments.settle_payment_link(folio.name, folio.payment_link_id, float(folio.payment_link_amount)))
					self.assertEqual(frappe.db.get_value("Reservation", res.name, "status"), "Confirmed")
					self.assertEqual(api.stay_due(res.name), 0.0)
					frappe.db.rollback(save_point="web_rooms_each")
