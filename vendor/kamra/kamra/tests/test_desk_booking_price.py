"""The front desk alone may type the price of a booking, new or saved, never
the rate card nor a group's rate, and it is worth the same money as when an
administrator types it."""

from __future__ import annotations

from unittest.mock import patch

import frappe
from frappe.utils import add_days, flt, nowdate

from kamra.api import (
	booking_options, cancel_reservation, create_booking, create_group_block, create_group_booking, get_quote,
	group_price_preview, move_reservation, reservation_detail, room_move_preview, set_room_rate, set_stay_prices,
	set_stay_total, stay_prices_preview, stay_rates, stay_total_preview, walk_in,
)
from kamra.localization import money_text
from kamra.tests.audit_fixtures import (
	PROP_A, AuditTestCase, ensure_user, make_property, make_room, make_room_type,
)

DESK = "ut.new.booking.desk@test.local"
KEEPER = "ut.new.booking.hk@test.local"


class TestTheDeskPricesANewBooking(AuditTestCase):
	properties = (PROP_A,)

	def setUp(self):
		super().setUp()
		ensure_user(DESK, ["Front Desk", "Housekeeping"])  # as the hotel's desk accounts
		ensure_user(KEEPER, ["Housekeeping"])
		make_property(PROP_A, rates_include_tax=1)
		self.rt = make_room_type(PROP_A, "NBK", base_price=1000)
		self.rooms = [make_room(PROP_A, self.rt, f"NB{n}") for n in range(1, 7)]
		self.nights = [str(add_days(nowdate(), n)) for n in (0, 1, 2)]
		self.out = str(add_days(nowdate(), 3))
		self.typed = [{"date": self.nights[0], "price": 1200}, {"date": self.nights[1], "price": 850.5}]
		self.total = [{"date": n, "price": 700} for n in self.nights]

	def as_user(self, user, fn, *a, **k):
		frappe.set_user(user)  # nosemgrep: frappe-setuser -- the role under test
		try:
			return fn(*a, **k)
		finally:
			frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- back to the fixture's user

	def money(self, name):
		res = frappe.get_doc("Reservation", name)
		m = reservation_detail(name).get("money") or {}
		return ([(flt(r.rate, 6), flt(r.hand_price, 2)) for r in res.night_rates], flt(res.amount_after_tax, 2),
		        flt(res.tax_amount, 2), {k: v for k, v in m.items() if isinstance(v, int | float)})

	def stay(self, user, prices):
		"""The quote, one booking, two rooms and a walk-in at these prices, made by `user`."""
		at = (PROP_A, self.rt, self.nights[0], self.out)
		quote = self.as_user(user, get_quote, *at, night_prices=prices)
		one = self.as_user(user, create_booking, *at, f"One {user}", night_prices=prices)["reservation"]
		two = self.as_user(user, create_group_booking, PROP_A, f"Two {user}", self.nights[0], self.out,
		                   [{"room_type": self.rt, "count": 1, "night_prices": prices}, {"room_type": self.rt, "count": 1}],
		                   f"Two {user}")["created"]
		names = [one, *two]
		said = (flt(quote["amount_after_tax"], 2), [self.money(n) for n in names])
		for n in names:
			self.as_user(user, cancel_reservation, n, reason="test")
		walk = self.as_user(user, walk_in, PROP_A, self.rt, self.rooms[0], self.out, f"Walk {user}",
		                    defer_check_in=1, night_prices=prices)["reservation"]
		said += (self.money(walk),)
		self.as_user(user, cancel_reservation, walk, reason="test")
		return said, one

	def test_the_desk_types_the_price_and_it_is_the_administrators_money(self):
		self.assertTrue(self.as_user(DESK, booking_options, PROP_A)["can_set_rate"])
		for prices, total in ((self.typed, 3050.5), (self.total, 2100)):
			desk, name = self.stay(DESK, prices)
			admin, _name = self.stay("Administrator", prices)
			self.assertEqual(desk, admin)
			self.assertEqual((desk[0], desk[1][0][1], desk[1][1][1], desk[2][1]), (total,) * 4)
			# who typed it stays on the booking
			self.assertEqual(frappe.get_all("Comment", filters={
				"reference_name": name, "content": ["like", "%Hand-set nightly prices%"]}, pluck="owner"), [DESK])

	def reprice(self, user):
		"""A saved booking: a night up, the total down, and another room at a typed rate, by `user`."""
		other = make_room_type(PROP_A, "NBX", base_price=1500)
		room = make_room(PROP_A, other, "NBX1")
		name = create_booking(PROP_A, self.rt, self.nights[0], self.out, f"Saved {user}")["reservation"]
		self.assertTrue(self.as_user(user, stay_rates, name)["can_set"])
		up = [{"date": self.nights[1], "price": 1300}]
		shown = self.as_user(user, stay_prices_preview, name, up)["new_amount"]
		self.as_user(user, set_stay_prices, name, up, expected_total=shown)
		said = [shown, self.money(name)]
		self.as_user(user, set_stay_total, name, 2222.22, seen_total=shown)
		said.append(self.money(name))
		fresh = create_booking(PROP_A, self.rt, self.nights[0], self.out, f"Moved {user}")["reservation"]
		pv = self.as_user(user, room_move_preview, fresh, room, "custom", 1100)
		self.assertTrue(pv["can_set_rate"])
		self.as_user(user, move_reservation, fresh, new_room=room, rate_mode="custom", agreed_rate=1100, confirm_price=1)
		said.append(self.money(fresh))
		self.as_user(user, cancel_reservation, fresh, reason="test")
		return said, name

	def test_the_desk_prices_a_saved_booking_and_it_is_the_administrators_money(self):
		desk, name = self.reprice(DESK)
		admin, _name = self.reprice("Administrator")
		self.assertEqual(desk, admin)
		self.assertEqual((desk[0], desk[1][1], desk[2][1], desk[3][1]), (3300, 3300, 2222.22, 3300))
		# who changed it, from how much to how much, stays on the booking
		said = frappe.get_all("Comment", filters={"reference_name": name, "comment_type": "Comment", "owner": DESK},
		                      pluck="content", order_by="creation asc")
		for text, old, new in (("Nightly prices changed", 1000, 1300), ("Total changed", 3300, 2222.22)):
			self.assertTrue(any(text in c and money_text(PROP_A, old) in c and money_text(PROP_A, new) in c
			                    for c in said), said)

	def test_the_new_price_shows_what_was_paid_outside_the_bills(self):
		"""Paid whole in the hotel's own cash book (3000): the box said nothing was paid and asked for the whole new total."""
		name = create_booking(PROP_A, self.rt, self.nights[0], self.out, "Outside")["reservation"]
		book = {name: {"whole": True, "amount": None, "slack": 0.0, "by": "Cash book 1", "card": None, "upto": 3000.0,
		               "keeps": 3000.0, "keeps_slack": 0.0}}
		with patch("kamra.reservation_state.paid_outside_bills_of", side_effect=lambda names, ask=False: {n: book[n] for n in names if n in book}):
			for total, left in ((3300, 300), (2700, -300)):
				pv = self.as_user(DESK, stay_total_preview, name, total)
				self.assertEqual((pv["paid"], pv["new_balance"]), (3000, left))

	def test_the_rate_card_and_a_group_rate_stay_closed_to_the_desk(self):
		with self.assertRaises(frappe.PermissionError):
			self.as_user(DESK, set_room_rate, PROP_A, self.rt, self.nights[0], self.nights[0], 500)
		block = [{"room_type": self.rt, "rooms_blocked": 1, "block_rate": 500}]
		self.assertFalse(self.as_user(DESK, group_price_preview, PROP_A, self.nights[0], self.out, block)["can_set_rate"])
		with self.assertRaises(frappe.PermissionError):
			self.as_user(DESK, create_group_block, PROP_A, "Block", self.nights[0], self.out, block)
		# an agent working for the desk types no price, nor does anyone who is not the desk
		at = (PROP_A, self.rt, self.nights[0], self.out)
		frappe.flags.kamra_agent_call = "Chat"
		try:
			with self.assertRaises(frappe.PermissionError):
				self.as_user(DESK, get_quote, *at, night_prices=self.typed)
		finally:
			frappe.flags.kamra_agent_call = None
		with self.assertRaises(frappe.PermissionError):
			self.as_user(KEEPER, create_booking, *at, "Keeper", night_prices=self.typed)
