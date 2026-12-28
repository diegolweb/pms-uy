"""How many people a confirmed booking is for, changed at the desk ("Change guests", 82C).

The case behind it: a couple in a double asks to bring one more. Their booking has already gone to a triple keeping its
price (as "Swap rooms" leaves it), and then becomes one for three. The total the desk sees is the one that is saved; a
platform's booking keeps its own."""

from __future__ import annotations

from unittest.mock import patch

import frappe

from kamra import api, checkin, localization, party_change, payments
from kamra.channel_manager import lock_channel_rates
from kamra.folio import open_folio
from kamra.tests.audit_fixtures import (
	AuditTestCase,
	d,
	ensure_user,
	make_property,
	make_reservation,
	make_room,
	make_room_type,
)

PROP = "UT Party Change"
DESK = "ut.party.desk@test.local"


def state(name: str) -> tuple:
	res = frappe.get_doc("Reservation", name)
	return (res.adults, res.children, res.room, res.amount_after_tax, res.tax_amount, res.advance_due, res.advance_paid,
	        [(str(r.stay_date), r.rate, r.hand_price) for r in res.night_rates])


class TestPartyChange(AuditTestCase):
	properties = (PROP,)

	def setUp(self):
		super().setUp()
		frappe.local.lang = "en"
		make_property(PROP, country="India", minimum_nights=1, maximum_nights=0, cleaning_fee=0, registration_fee=0)
		# as the hotel has them: the triple is 100 for two and 130 for three, 130 too for two while a double is free
		self.trp = make_room_type(
			PROP, "TRP", base_price=100, base_occupancy=2, adults_capacity=3, children_capacity=2,
			max_total_occupants=3, extra_adult_price=30, child_price=30, children_within_base_occupancy=1,
			single_occupancy_price=0, full_price_while_smaller_free=1)
		self.dbl = make_room_type(PROP, "DBL", base_price=90, base_occupancy=2, adults_capacity=2,
		                          children_capacity=1, max_total_occupants=2)
		self.d1, self.d2 = (make_room(PROP, self.dbl, n) for n in ("PD1", "PD2"))
		self.t1, self.t2 = (make_room(PROP, self.trp, n) for n in ("PT1", "PT2"))
		for rt in (self.trp, self.dbl):
			frappe.clear_document_cache("Room Type", rt)
		ensure_user(DESK, ["Front Desk"])

	def booked(self, rt=None, room=None, **kw):
		return make_reservation(PROP, rt or self.dbl, d(20), d(22), room=room or self.d1, **{"auto_price": 1, **kw}).name

	def in_a_triple(self, **kw) -> str:
		"""A booking for two sold in a double, in a triple now at the double's price."""
		name = self.booked(**kw)
		was = frappe.db.get_value("Reservation", name, "amount_after_tax")
		api.move_reservation(name, self.t1, rate_mode="source")
		self.assertEqual(frappe.db.get_value("Reservation", name, "amount_after_tax"), was)
		return name

	def change(self, name: str, adults: int, children: int = 0, keep: int = 0) -> tuple[dict, dict]:
		"""What the box does, by the front desk: looks at it, then saves the total it showed, or the one it has (`keep`)."""
		frappe.set_user(DESK)  # nosemgrep: frappe-setuser -- the role under test
		try:
			was = state(name)
			seen = party_change.party_preview(name, adults, children)
			self.assertEqual(state(name), was)  # looking writes nothing
			total = seen["current_amount" if keep else "new_amount"]
			out = party_change.change_party(name, adults, children, expected_total=total, keep_price=keep)
		finally:
			frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- back to the fixture user
		now = state(name)
		self.assertEqual((now[0], now[1]), (adults, children))
		self.assertEqual((now[3], out["amount_after_tax"]), (total,) * 2)  # seen is saved, to the cent
		if not frappe.db.get_value("Reservation", name, "group_booking"):  # the group's main room pays the nights of the others
			self.assertEqual(round(api._checkout_projection([name])[name].total, 2), round(now[3], 2))  # and billed
		self.assertEqual(now[6], was[6])  # what is paid is not touched
		return seen, out

	def refused(self, name: str, text: str, *args, exc=frappe.ValidationError, **kw) -> None:
		was = state(name)
		with self.assertRaisesRegex(exc, text):
			party_change.change_party(name, *args, **kw)
		self.assertEqual(state(name), was)

	def test_one_more_in_the_triple_pays_it_for_three_every_night_and_nobody_else_changes(self):
		other = self.booked(self.trp, self.t2)
		name, was_other = self.in_a_triple(), state(other)
		api.record_advance(name, 50, "Cash", reference="UT 82C")
		seen, _out = self.change(name, 3)
		rates = [n[1] for n in state(name)[7]]
		self.assertEqual(rates, [130.0, 130.0])
		self.assertEqual((seen["current_amount"] < seen["new_amount"], seen["paid"], seen["kept"]), (True, 50.0, None))
		self.assertEqual(seen["new_balance"], round(seen["new_amount"] - 50, 2))
		self.assertEqual(round(api._stay_balance(name)["due"], 2), seen["new_balance"])
		self.assertEqual(state(other), was_other)
		self.assertTrue(frappe.db.exists("Agent Action Log", {"reference_name": name, "action_type": "change_party"}))
		self.assertTrue(frappe.db.exists("Comment", {"reference_name": name, "content": ("like", "Guests changed: adults 2 → 3%")}))
		# and the guided check-in asks for one more document, that the registration card then holds
		def missing() -> list:
			return checkin.checkin_flow(name)["ids"]["missing"]
		self.assertIn("2 more adults", missing())
		people = [{"full_name": f"UT Party {n}", "nationality": "Uruguay", "id_type": "Passport", "id_number": f"UT82C{n}"}
		          for n in (2, 3)]
		api.update_occupants(name, people[:1])
		self.assertIn("1 more adult", missing())
		api.update_occupants(name, people)
		self.assertFalse([m for m in missing() if "more adult" in m])
		card = api.registration_card(name)
		self.assertEqual((card["readiness"]["pax"], [o["full_name"] for o in card["occupants"]]), (3, ["UT Party 2", "UT Party 3"]))

	def test_the_total_kept_stays_to_the_cent_until_the_desk_charges_the_party_s_price(self):
		name = self.in_a_triple()
		api.record_advance(name, 50, "Cash", reference="UT 82C")
		was = state(name)
		seen, _out = self.change(name, 3, keep=1)
		self.assertEqual((seen["new_amount"], seen["kept_balance"]), (260.0, 130.0))
		self.assertEqual((state(name)[0], state(name)[3:]), (3, was[3:]))  # three, and not a night moved
		self.assertEqual(round(api._stay_balance(name)["due"], 2), 130.0)
		self.assertTrue(frappe.db.exists("Agent Action Log", {
			"reference_name": name, "action_type": "change_party", "rationale": ("like", "%price kept%")}))
		self.assertTrue(frappe.db.exists("Comment", {
			"reference_name": name, "content": ("like", "Guests changed: adults 2 → 3%The total stays at%")}))
		res = frappe.get_doc("Reservation", name)
		res.special_requests = "UT 82C"
		res.save(ignore_permissions=True)
		self.assertEqual(state(name)[3:], was[3:])
		self.refused(name, "not the", 3, expected_total=180, exc=api.PriceConfirmationRequired)  # the price for three is 260
		self.assertFalse(party_change.change_party(name, 3, expected_total=180, keep_price=1)["link_notice"])
		self.assertEqual(state(name)[3:], was[3:])
		frappe.db.savepoint("ut_82c_longer")
		api.amend_stay(name, d(20), d(23), confirm_price=1)
		self.assertEqual([n[1] for n in state(name)[7]], [90.0, 90.0, 130.0])  # the added night, for three
		frappe.db.rollback(save_point="ut_82c_longer")
		frappe.local.document_cache = {}
		seen, _out = self.change(name, 3)  # and later, with the box ticked
		self.assertEqual((seen["changes"], seen["current_amount"], seen["new_amount"]), (False, 180.0, 260.0))
		self.assertEqual([n[1] for n in state(name)[7]], [130.0, 130.0])
		self.assertFalse(frappe.db.get_value("Reservation", name, "price_kept_for"))
		self.assertEqual(party_change.party_preview(name, 3)["difference"], 0.0)  # charged once: nothing else to offer

	def test_a_total_on_half_a_cent_is_saved_as_it_is_shown(self):
		name = self.in_a_triple()
		frappe.db.set_value("Room Type", self.trp, "base_price", 100.0025)  # two nights for three: 260.005, to be rounded
		frappe.clear_document_cache("Room Type", self.trp)
		shown = party_change.party_preview(name, 3)["new_amount"]
		party_change.change_party(name, 3, expected_total=shown)
		self.assertEqual(frappe.db.get_value("Reservation", name, "amount_after_tax"), shown)

	def test_a_voucher_s_total_and_a_typed_night_s_are_kept_too(self):
		frappe.get_doc({"doctype": "Discount Voucher", "property": PROP, "voucher_code": "UT82K", "discount_type": "Percent",
			"value": 10, "min_nights": 1, "max_uses": 0}).insert(ignore_permissions=True)
		typed = self.booked(self.trp, self.t2)
		night = [{"date": d(20), "price": 77}]
		make_reservation(PROP, self.dbl, d(20), d(22), room=self.d2)
		api.set_stay_prices(typed, night, expected_total=api.stay_prices_preview(typed, night)["new_amount"])
		for name in (self.in_a_triple(voucher=frappe.db.get_value("Discount Voucher", {"voucher_code": "UT82K"})), typed):
			was = state(name)
			self.change(name, 3, keep=1)
			frappe.get_doc("Reservation", name).save(ignore_permissions=True)
			self.assertEqual(state(name)[3:], was[3:])

	def test_back_to_two_is_the_usual_rule_and_what_was_paid_over_stays_with_the_booking(self):
		name = self.booked(self.trp, self.t1, adults=3)
		total = state(name)[3]
		api.record_advance(name, total, "Cash", reference="UT 82C")
		seen, _out = self.change(name, 2)  # a double is free: the triple is full price
		self.assertEqual((seen["new_amount"], seen["new_balance"]), (total, 0.0))
		self.change(name, 3)
		make_reservation(PROP, self.dbl, d(20), d(22), room=self.d1)
		make_reservation(PROP, self.dbl, d(20), d(22), room=self.d2)
		seen, _out = self.change(name, 2)  # none is: the price for two
		self.assertEqual([n[1] for n in state(name)[7]], [100.0, 100.0])
		self.assertEqual((seen["paid"], seen["new_balance"]), (total, round(seen["new_amount"] - total, 2)))

	def test_a_voucher_and_a_typed_night_stay(self):
		frappe.get_doc({"doctype": "Discount Voucher", "property": PROP, "voucher_code": "UT82C", "discount_type": "Percent",
			"value": 10, "min_nights": 1, "max_uses": 0}).insert(ignore_permissions=True)
		name = self.in_a_triple(voucher=frappe.db.get_value("Discount Voucher", {"voucher_code": "UT82C"}))
		self.change(name, 3)
		self.assertEqual(frappe.db.get_value("Reservation", name, "discount_amount"), 26.0)
		name = self.booked(self.trp, self.t2)
		api.set_stay_prices(name, [{"date": d(20), "price": 77}],
			expected_total=api.stay_prices_preview(name, [{"date": d(20), "price": 77}])["new_amount"])
		seen, _out = self.change(name, 3)
		self.assertEqual(([(n[1], n[2]) for n in state(name)[7]], seen["kept"]), ([(77.0, 77.0), (130.0, 0.0)], "nights"))

	def test_a_platforms_booking_keeps_its_total_whoever_priced_it(self):
		for channel, collect, kept in (("Booking.com", None, "platform"), ("Airbnb", None, "collected"),
		                               ("Booking.com", "Virtual card", "collected"), ("Expedia", "OTA", "collected")):
			for auto in (0, 1):
				with self.subTest(channel=channel, collect=collect, auto=auto):
					frappe.db.savepoint("ut_82c")
					name = self.booked(source="OTA", channel=channel, ota_collect=collect, auto_price=auto,
					                   **({} if auto else {"amount_after_tax": 1050}))
					if not auto:
						res = frappe.get_doc("Reservation", name)
						lock_channel_rates(res, 1050)
						res.save(ignore_permissions=True)
					api.move_reservation(name, self.t1, rate_mode="source")
					was = state(name)
					seen, _out = self.change(name, 3)
					self.assertEqual((state(name)[3:], seen["kept"], seen["channel"]), (was[3:], kept, channel))
					page = api.reservation_detail(name)["money"]  # and what is paid, and left, is what its page says (84C)
					self.assertEqual((seen["paid"], seen["new_balance"]), (page["paid"], page["due"]))
					if collect == "OTA":
						self.assertEqual((seen["paid"], seen["new_balance"]), (was[3], 0.0))
					frappe.get_doc("Reservation", name).save(ignore_permissions=True)  # nor when somebody saves it again
					self.assertEqual(state(name)[3:], was[3:])
					frappe.db.rollback(save_point="ut_82c")
					frappe.local.document_cache = {}

	def test_what_it_refuses_leaves_the_booking_as_it_was(self):
		name = self.booked()
		text = r"Room PD1 \(UT DBL\) sleeps 2\. To add guests, change the room first\."
		self.refused(name, text, 3, expected_total=1)
		self.refused(name, text, 2, 1, expected_total=1)
		with self.assertRaisesRegex(frappe.ValidationError, text):
			party_change.party_preview(name, 3)
		self.refused(name, "at least one adult", 0, 1, expected_total=1)
		triple = self.in_a_triple(room=self.d2)
		free = make_reservation(PROP, self.dbl, d(20), d(22), auto_price=1).name
		self.refused(free, r"A UT DBL room sleeps 2\.", 3, expected_total=1)
		name = triple
		self.refused(name, "re-prices the stay", 3, exc=api.PriceConfirmationRequired)
		self.refused(name, "not the", 3, expected_total=state(name)[3], exc=api.PriceConfirmationRequired)
		frappe.db.set_value("Reservation", name, "status", "Pending Payment")
		self.refused(name, "confirmed booking", 3, expected_total=1)
		frappe.db.set_value("Reservation", name, "status", "Confirmed")
		frappe.flags.kamra_agent_call = "Chat"
		frappe.set_user(DESK)  # nosemgrep: frappe-setuser -- the assistant working for the desk
		try:
			for call in (party_change.party_preview, party_change.change_party):
				self.assertRaises(frappe.PermissionError, call, name, 3)
		finally:
			frappe.flags.kamra_agent_call = None
			frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- back to the fixture user

	def test_the_link_for_the_total_before_is_annulled(self):
		frappe.get_doc({"doctype": "Payment Gateway Settings", "property": PROP, "gateway": "Razorpay", "enabled": 1,
			"test_mode": 0, "key_id": "ut_key", "key_secret": "ut-not-a-secret"}).insert(ignore_permissions=True)
		name = self.in_a_triple()
		folio = open_folio(frappe.get_doc("Reservation", name))
		with patch.object(localization, "create_gateway_link", return_value=("ut82c", "https://pay.example.test/ut82c")):
			payments.create_payment_link(folio, state(name)[3])
		self.assertEqual(frappe.db.get_value(payments.RECORD, {"link_id": "ut82c"}, "state"), "Open")
		with patch.object(localization, "cancel_gateway_link", return_value={}) as cancelled:
			_seen, out = self.change(name, 3)
		self.assertEqual(len(cancelled.call_args_list), 1)
		self.assertEqual(frappe.db.get_value(payments.RECORD, {"link_id": "ut82c"}, "state"), "Annulled")
		self.assertIn("annulled", out["link_notice"])

	def test_in_a_group_only_that_room_changes_and_the_group_adds_up(self):
		out = api.create_group_booking(PROP, "UT Party", d(20), d(22), [{"room_type": self.trp, "count": 2, "adults": 2}],
		                               guest_name="UT Party", phone="+910000082003", master_index=0, master_pays="Room only")
		main, other = out["created"]
		for n in (main, other):
			frappe.db.set_value("Reservation", n, "status", "Confirmed")
		make_reservation(PROP, self.dbl, d(20), d(22), room=self.d1)
		make_reservation(PROP, self.dbl, d(20), d(22), room=self.d2)
		api.record_advance(main, 100, "Cash", reference="UT 82C")
		for n in (main, other):  # from the full price to the one for two, now that no double is free
			res = frappe.get_doc("Reservation", n)
			res.rate_lock_key = None
			res.save(ignore_permissions=True)
		due, was_main = api._stay_balance(main)["due"], state(main)
		seen, _out = self.change(other, 3)
		self.assertGreater(seen["difference"], 0)
		self.assertEqual(state(main), was_main)
		self.assertEqual(round(api._stay_balance(main)["due"] - due, 2), seen["difference"])
