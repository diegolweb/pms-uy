"""How many people a confirmed booking is for, changed at the desk ("Change guests", 82C).

The case behind it: a couple in a double asks to bring one more. Their booking has already gone to a triple keeping its
price (as "Swap rooms" leaves it), and then becomes one for three. The total the desk sees is the one that is saved; a
platform's booking keeps its own."""

from __future__ import annotations

from unittest.mock import patch

import frappe

from kamra import api, checkin, localization, night_audit, party_change, payments
from kamra import channel_manager as cm
from kamra import channel_payments as cp
from kamra import folio as folio_mod
from kamra.channel_manager import lock_channel_rates
from kamra.channels import channex
from kamra.folio import open_folio, party_lines, split_folio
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


class TestFolioBeforeCheckIn(AuditTestCase):
	"""89B: the desk opens the folio of a confirmed booking to charge an extra before the guest comes."""

	properties = (PROP,)

	def test_the_folio_opens_before_check_in_and_the_stay_costs_the_same(self):
		frappe.local.lang = "en"
		make_property(PROP, country="India", minimum_nights=1, maximum_nights=0, cleaning_fee=15, registration_fee=0)
		rt = make_room_type(PROP, "DBL", base_price=90, adults_capacity=2, max_total_occupants=2)
		rooms = [make_room(PROP, rt, n) for n in ("PD1", "PD2", "PD3")]
		ensure_user(DESK, ["Front Desk"])
		revenue = ensure_user("ut.party.revenue@test.local", ["Revenue Manager"])

		def as_(user, fn, *args):
			frappe.set_user(user)  # nosemgrep: frappe-setuser -- the role under test
			try:
				return fn(*args)
			finally:
				frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- back to the fixture user

		def money(name):
			m = api.reservation_detail(name)["money"]
			return m["total"], m["paid"], m["due"]

		name, other = (make_reservation(PROP, rt, d(20), d(22), room=room, auto_price=1).name for room in rooms[:2])
		was = money(name)
		self.assertRaises(frappe.PermissionError, as_, revenue, api.open_booking_folio, name)
		opened = as_(DESK, api.open_booking_folio, name)
		self.assertEqual((as_(DESK, api.open_booking_folio, name), money(name)), (opened, was))
		self.assertEqual(api.reservation_detail(name)["folio_name"], opened)
		as_(DESK, api.add_folio_charge, opened, "Misc", "UT", 25)
		self.assertEqual(money(name)[0], was[0] + 25)
		# an advance on no folio would stop counting
		frappe.db.set_value("Reservation", other, "advance_paid", 50)
		self.assertRaisesRegex(frappe.ValidationError, "on no folio", api.open_booking_folio, other)
		self.assertFalse(frappe.db.exists("Folio", {"reservation": other}))
		frappe.db.set_value("Reservation", other, {"advance_paid": 0, "status": "Cancelled"})
		self.assertRaisesRegex(frappe.ValidationError, "confirmed", api.open_booking_folio, other)


class TestThePlatformsDifference(AuditTestCase):
	"""89B: a platform sold a double for two, the hotel gave them a triple and now they are three. The platform does not
	charge the third: the hotel does, once and by how much the desk says, and stops when the platform charges it."""

	properties = (PROP,)

	def setUp(self):
		super().setUp()
		frappe.local.lang = "en"
		make_property(PROP, country="India", minimum_nights=1, maximum_nights=0, cleaning_fee=0, registration_fee=0,
		              waive_no_show_fee_for_ota=1, free_cancel_days=0)
		self.currency = frappe.db.get_value("Property", PROP, "currency")
		# two nights: the double 180; the triple 200 for two, 260 for three, 320 for four
		self.trp = make_room_type(
			PROP, "TRP", base_price=100, base_occupancy=2, adults_capacity=4, children_capacity=2, max_total_occupants=4,
			extra_adult_price=30, child_price=30, full_price_while_smaller_free=1)
		self.dbl = make_room_type(PROP, "DBL", base_price=90, base_occupancy=2, adults_capacity=2, max_total_occupants=2)
		self.d1, _d2 = (make_room(PROP, self.dbl, n) for n in ("PD1", "PD2"))
		self.t1, self.t2 = (make_room(PROP, self.trp, n) for n in ("PT1", "PT2"))
		for rt in (self.trp, self.dbl):
			frappe.clear_document_cache("Room Type", rt)
		self.conn = frappe.get_doc({"doctype": "Channel Manager Connection", "property": PROP, "provider": "AioSell",
			"active": 1, "external_property_id": "ut89b"}).insert(ignore_permissions=True)
		for ext, rt in (("dbl", self.dbl), ("trp", self.trp)):
			frappe.get_doc({"doctype": "Channel Room Mapping", "connection": self.conn.name, "room_type": rt,
				"external_room_id": ext}).insert(ignore_permissions=True)
		ensure_user(DESK, ["Front Desk"])

	def sent(self, ref: str, total: float, how: str = "ota", adults: int = 2, status: str = "new", nights: int = 2,
	         room: str = "dbl", channel: str = "Airbnb", ptype: str = "bank_transfer") -> dict:
		"""What the platform says of the booking, by the way it comes."""
		ci = d(20)
		(event,) = channex.revision_events({"id": f"rev-{frappe.generate_hash(length=8)}", "ota_reservation_code": ref,
			"ota_name": channel, "status": status, "amount": f"{total:.2f}", "currency": self.currency,
			"payment_collect": how, "payment_type": ptype, "customer": {"name": "UT", "surname": "Party"},
			"rooms": [{"checkin_date": ci, "checkout_date": d(20 + nights), "room_type_id": room, "rate_plan_id": "rp",
			           "amount": f"{total:.2f}", "days": {d(20 + n): f"{total / nights:.2f}" for n in range(nights)},
			           "occupancy": {"adults": adults, "children": 0}}]})
		return cm._apply_event(self.conn, event)

	def sold(self, total: float = 180, room: str = "dbl", moved: bool = True, **kw) -> str:
		"""A booking for two of a platform, in a triple now at the price it was sold at."""
		self.ref = f"UT89B-{frappe.generate_hash(length=8)}"
		self.assertEqual(self.sent(self.ref, total, room=room, **kw)["result"], "booked")
		name = frappe.db.get_value("Reservation", {"property": PROP, "ota_ref": self.ref})
		if moved and room == "dbl":
			api.move_reservation(name, self.t1, rate_mode="source")
		self.assertEqual(api._stay_balance(name)["total"], total)
		return name

	def as_desk(self, fn, *args, **kw):
		frappe.set_user(DESK)  # nosemgrep: frappe-setuser -- the role under test
		try:
			return fn(*args, **kw)
		finally:
			frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- back to the fixture user

	def seen(self, name: str, adults: int) -> dict:
		return self.as_desk(party_change.party_preview, name, adults)

	def change(self, name: str, adults: int, extra: float | None) -> dict:
		seen = self.seen(name, adults)
		return self.as_desk(party_change.change_party, name, adults, expected_total=seen["current_amount"], keep_price=1,
		                    extra_amount=extra, expected_extra=(seen["extra"] or {}).get("amount"))

	def live(self, name: str) -> list[float]:
		return [x.amount for x in party_lines(name)]

	def money(self, name: str) -> tuple:
		m = api.reservation_detail(name)["money"]
		return m["total"], m["paid"], m["due"]

	def test_what_is_proposed_is_the_person_and_never_the_promotion_nor_twice_the_room(self):
		for total, room, adults, asks in (
				(180, "dbl", 3, 80), (150, "dbl", 3, 80), (220, "dbl", 3, 40), (260, "trp", 3, 0), (180, "dbl", 2, 0),
				(180, "dbl", 1, 0)):
			for how, collect in (("charge", "ota"), ("total", "property")):
				with self.subTest(total=total, room=room, adults=adults, how=how):
					frappe.db.savepoint("ut_89b")
					name = self.sold(total, room, how=collect, channel="Expedia")
					extra = self.seen(name, adults)["extra"]
					self.assertEqual((extra["how"], extra["suggested"], extra["amount"]), (how, asks, 0))
					frappe.db.rollback(save_point="ut_89b")
					frappe.local.document_cache = {}
		name = self.sold()
		frappe.db.set_value("Reservation", name, {"ota_sent": None})  # an old one: only what is missing to today's price
		self.assertEqual(self.seen(name, 3)["extra"]["suggested"], 80)
		frappe.db.set_value("Room Type", self.trp, {"base_price": 0, "extra_adult_price": 0})
		frappe.clear_document_cache("Room Type", self.trp)
		self.assertIsNone(self.seen(name, 3)["extra"]["suggested"])  # a night with no price: the desk types it

	def test_two_three_four_two_is_one_charge_at_a_time_and_each_screen_says_it(self):
		name = self.sold()
		self.assertEqual(self.money(name), (180, 180, 0))
		seen = self.seen(name, 3)["extra"]
		self.assertEqual((seen["with_tax"], seen["now_price"], seen["sold_price"], seen["sold_type"], seen["sold_guests"],
		                  seen["balance"]), (80, 260, 180, "UT DBL", 2, 0))
		self.change(name, 3, 80)
		self.assertEqual((self.live(name), self.money(name)), ([80], (260, 180, 80)))
		row = frappe.get_doc("Folio Charge", folio_mod.party_difference(name).row)
		self.assertEqual((row.charge_type, row.auto_posted, row.description, str(row.stay_date)),
		                 ("Misc", 0, "Extra guest, 2 nights", d(20)))
		self.assertEqual(api._stay_balances([name])[name]["due"], 80)
		self.assertEqual(frappe.db.get_value("Reservation", name, "amount_after_tax"), 180)
		# the same again changes nothing, and who saw another figure is refused
		self.change(name, 3, 80)
		self.assertRaisesRegex(api.PriceConfirmationRequired, "is .*80.* now, not the .*0", self.as_desk,
		                       party_change.change_party, name, 3, expected_total=180, extra_amount=80, expected_extra=0)
		self.assertEqual(self.live(name), [80])
		self.assertEqual(self.seen(name, 4)["extra"]["suggested"], 140)
		self.change(name, 4, 140)
		self.assertEqual((self.live(name), self.money(name)), ([140], (320, 180, 140)))
		self.change(name, 4, None)  # not said: it stays
		self.assertEqual(self.live(name), [140])
		self.assertEqual(self.seen(name, 2)["extra"]["suggested"], 0)
		self.assertEqual(self.change(name, 2, 0)["credit"], 0)
		self.assertEqual((self.live(name), self.money(name)), ([], (180, 180, 0)))

	def test_the_charge_keeps_its_mark_when_it_is_corrected_moved_or_split(self):
		name = self.sold()
		self.change(name, 3, 80)
		mine = folio_mod.party_difference(name)
		out = api.correct_folio_charge(mine.folio, mine.row, reason="UT", amount=60, idempotency_key="ut-89b")
		again = api.correct_folio_charge(mine.folio, mine.row, reason="UT", amount=60, idempotency_key="ut-89b")
		self.assertEqual((again["reversal"], again["repost"]), (out["reversal"], out["repost"]))
		self.assertEqual(self.live(name), [60])
		self.assertEqual(self.seen(name, 3)["extra"]["amount"], 60)
		extra = folio_mod.split_folio(name)
		folio_mod.transfer_charge(mine.folio, folio_mod.party_difference(name).row, extra)
		self.assertEqual((self.live(name), folio_mod.party_difference(name).folio), ([60], extra))
		self.change(name, 3, 70)
		self.assertEqual((self.live(name), folio_mod.party_difference(name).folio), ([70], extra))
		folio_mod.split_charge(extra, folio_mod.party_difference(name).row, mine.folio, amount=30)
		seen = self.seen(name, 3)["extra"]
		self.assertEqual((seen["amount"], bool(seen["stuck"])), (70, True))
		self.assertRaisesRegex(frappe.ValidationError, "split", self.change, name, 3, 80)
		self.change(name, 3, 70)  # as it is, the rest can be saved
		api.cancel_reservation(name, waive_fee=1)
		self.assertEqual(self.live(name), [])  # and both parts go with the stay

	def test_the_hotel_collects_it_goes_in_the_total_and_comes_off_whole(self):
		for total in (180, 199.99):
			with self.subTest(total=total):
				name = self.sold(total, how="property", channel="Booking.com", moved=total == 180)
				if total != 180:
					api.move_reservation(name, self.t2, rate_mode="source")
				asks = self.seen(name, 3)["extra"]["suggested"]
				self.assertEqual(asks, 80 if total == 180 else 60.01)
				self.change(name, 3, asks)
				self.assertEqual((self.money(name), self.live(name)), ((round(total + asks, 2), 0, round(total + asks, 2)), []))
				seen = self.seen(name, 3)["extra"]
				self.assertEqual((seen["amount"], seen["suggested"], seen["balance"]), (asks, asks, total))
				self.change(name, 3, 50)
				self.assertEqual(self.money(name)[0], round(total + 50, 2))
				self.change(name, 2, 0)
				self.assertEqual(self.money(name), (total, 0, total))
		# the platform sends another price: it stands, as over any total set by hand
		self.change(name, 3, 60)
		self.sent(self.ref, 260, how="property", channel="Booking.com", adults=3, status="modified")
		self.assertEqual((self.money(name)[0], self.live(name)), (260, []))

	def test_the_virtual_card_pays_its_part_and_the_guest_theirs(self):
		name = self.sold(channel="Booking.com", ptype="credit_card")
		self.assertEqual(frappe.db.get_value("Reservation", name, "ota_collect"), "Virtual card")
		self.assertEqual((self.seen(name, 3)["extra"]["how"], self.seen(name, 3)["extra"]["balance"]), ("charge", 0))
		self.change(name, 3, 80)
		c = api.reservation_detail(name)["collection"]
		self.assertEqual((c["due"], c["guest_owes"]), (180, 80))

	def test_the_other_room_of_the_same_guest_does_not_move(self):
		a, b = self.sold(moved=False), self.sold(moved=False)
		api.move_reservation(a, self.t1, rate_mode="source")
		api.move_reservation(b, self.t2, rate_mode="source")
		frappe.db.set_value("Reservation", b, "guest", frappe.db.get_value("Reservation", a, "guest"))
		group = frappe.get_doc({"doctype": "Group Booking", "property": PROP, "group_name": "UT 89B", "status": "Confirmed",
			"master_pays": "Room only", "master_reservation": a}).insert(ignore_permissions=True, ignore_mandatory=True).name
		for grouped in (False, True):
			for name in (a, b) if grouped else ():
				frappe.db.set_value("Reservation", name, "group_booking", group)
			frappe.local.document_cache = {}
			was = self.money(a), state(a)
			self.change(b, 3, 80)
			self.assertEqual(((self.money(a), state(a)), self.money(b), self.live(a)), (was, (260, 180, 80), []))
			if grouped:
				api.cancel_reservation(a, waive_fee=1)
				self.assertEqual((self.live(b), self.money(b)), ([80], (260, 180, 80)))
			else:
				self.change(b, 2, 0)

	def pay(self, name: str, amount: float) -> None:
		api.record_advance(name, amount, "Cash", reference="UT 89B")

	def test_who_does_not_come_does_not_pay_it_and_gets_back_what_they_paid(self):
		def cancelled(name):
			api.cancel_reservation(name, waive_fee=1)

		def by_the_platform(name):
			(e,) = channex.revision_events({"id": f"cxl-{self.ref}", "status": "cancelled", "currency": self.currency,
			                                "ota_reservation_code": self.ref, "ota_name": "Airbnb"})
			cm._apply_event(self.conn, e)

		def no_show(name):
			frappe.db.set_value("Property", PROP, "business_date", d(20))
			frappe.clear_document_cache("Property", PROP)
			said = night_audit.no_show_preview(name)
			self.assertEqual(said["credit_after"], said["paid"])
			night_audit.eod_mark_no_show(name)

		for ends in (cancelled, by_the_platform, no_show):
			for paid in (0, 80):
				with self.subTest(ends=ends.__name__, paid=paid):
					frappe.db.savepoint("ut_89b")
					name = self.sold()
					self.change(name, 3, 80)
					if paid:
						self.pay(name, paid)
						self.assertEqual(self.money(name), (260, 260, 0))
					ends(name)
					self.assertIn(frappe.db.get_value("Reservation", name, "status"), ("Cancelled", "No Show"))
					self.assertEqual((self.live(name), api._stay_balance(name)["due"]), ([], -paid))
					back = api.reservation_detail(name)["collection"]
					self.assertEqual((back or {}).get("guest_refund") or 0, paid)  # what the page says goes back
					frappe.db.rollback(save_point="ut_89b")
					frappe.local.document_cache = {}

	def notes(self, name: str, text: str) -> int:
		return frappe.db.count("Comment", {"reference_name": name, "content": ("like", f"%{text}%")})

	def test_the_platform_charges_it_now_so_the_hotel_does_not(self):
		for paid in (0, 80):
			with self.subTest(paid=paid):
				frappe.db.savepoint("ut_89b")
				name = self.sold(150)
				self.change(name, 3, 80)
				if paid:
					self.pay(name, paid)
				# only the price moves, by less than the person costs: it stays, and the desk is told to look
				self.sent(self.ref, 190, status="modified")
				self.assertEqual((self.live(name), self.notes(name, "check it")), ([80], 1))
				self.sent(self.ref, 270, adults=3, status="modified")
				self.assertEqual((self.live(name), self.notes(name, "now collects the extra guest")), ([], 1))
				self.assertEqual(self.money(name)[0::2], (270, 0))
				self.assertEqual(self.notes(name, "has taken"), 1 if paid else 0)  # and what to give back
				frappe.db.rollback(save_point="ut_89b")
				frappe.local.document_cache = {}

	def test_three_at_the_same_price_is_not_charged_by_the_platform(self):
		name = self.sold()
		self.change(name, 3, 80)
		self.sent(self.ref, 180, adults=3, status="modified")
		self.assertEqual((self.live(name), self.notes(name, "check it")), ([80], 1))

	def test_in_house_it_goes_too_when_the_platform_charges_it(self):
		name = self.sold()
		self.change(name, 3, 80)
		doc = frappe.get_doc("Reservation", name)
		doc.status = "Checked In"
		doc.save(ignore_permissions=True)
		cp.post_platform_payment(doc)
		self.assertEqual(round(api._checkout_projection([name])[name].due, 2), 80)
		self.sent(self.ref, 260, adults=3, status="modified")
		self.assertEqual((self.live(name), round(api._checkout_projection([name])[name].due, 2)), ([], 0))

	def test_other_dates_or_another_room_leave_it_and_tell_the_desk(self):
		name = self.sold()
		self.change(name, 3, 80)
		api.move_reservation(name, self.t2, rate_mode="source")
		self.assertEqual(self.notes(name, "check it"), 0)  # the same type: nothing to look at
		api.amend_stay(name, d(20), d(23), confirm_price=1)
		self.assertEqual((self.live(name), self.notes(name, "check it")), ([80], 1))

	def test_the_link_for_another_amount_goes_and_a_paid_one_stops_the_change(self):
		frappe.get_doc({"doctype": "Payment Gateway Settings", "property": PROP, "gateway": "Razorpay", "enabled": 1,
			"test_mode": 0, "key_id": "ut_key", "key_secret": "ut-not-a-secret"}).insert(ignore_permissions=True)
		name = self.sold()
		self.change(name, 3, 80)
		with patch.object(localization, "create_gateway_link", return_value=("ut89b", "https://pay.example.test/ut89b")):
			payments.create_payment_link(folio_mod.party_difference(name).folio, 80)
		link = {"link_id": "ut89b"}
		with patch.object(payments, "annul_link", side_effect=payments.LinkAlreadyPaid):
			frappe.db.savepoint("ut_89b_paid")
			self.assertRaises(payments.LinkAlreadyPaid, self.change, name, 3, 60)
			frappe.db.rollback(save_point="ut_89b_paid")
		with patch.object(localization, "cancel_gateway_link", return_value={}):
			self.change(name, 3, 80)
			self.assertEqual(frappe.db.get_value(payments.RECORD, link, "state"), "Open")
			out = self.change(name, 3, 60)
		self.assertEqual((frappe.db.get_value(payments.RECORD, link, "state"), self.live(name)), ("Annulled", [60]))
		self.assertIn("annulled", out["link_notice"])

	def test_what_was_paid_and_is_no_longer_charged_is_said(self):
		name = self.sold()
		self.change(name, 3, 80)
		self.pay(name, 80)
		self.assertEqual(self.seen(name, 2)["extra"]["balance"], -80)
		self.assertEqual(self.change(name, 2, 0)["credit"], 80)
		self.assertEqual(self.notes(name, "has taken"), 1)

	def test_what_was_paid_for_who_does_not_come_is_the_guests_till_it_is_given_back(self):
		"""The platform's line of the check-in is what it charged, whatever the guest paid here for one more (91C): taken for the
		platform's own money, the 80 came off it, nothing said they were owed and, given back, the guest was asked for them."""
		def back(name):
			frappe.local.document_cache = {}
			page = api.reservation_detail(name)
			listed = [x["amount"] for x in cp.to_collect(PROP)["rows"] if x["name"] == name and x["state"] == "refund"]
			return page["money"]["due"], page["collection"]["refund"], sum(listed)

		for how, owed in (("off", 80), ("less", 50), ("platform", 80)):
			with self.subTest(how=how):
				frappe.db.savepoint("ut_91c")
				name = self.sold()
				self.change(name, 3, 80)
				self.pay(name, 80)
				self.assertEqual(back(name), (0, 0, 0))
				if how == "platform":
					self.sent(self.ref, 260, adults=3, status="modified")
				else:
					self.change(name, 2 if how == "off" else 3, 80 - owed)
				self.assertEqual(back(name), (0, owed, owed))
				doc = frappe.get_doc("Reservation", name)
				doc.status = "Checked In"
				doc.save(ignore_permissions=True)
				cp.post_platform_payment(doc)
				self.assertEqual(sum(x.amount for x in cp.platform_payment_lines(name)), 260 if how == "platform" else 180)
				self.assertEqual((back(name), round(api._checkout_projection([name])[name].due, 2)), ((0, owed, owed), -owed))
				api.refund_folio_payment(open_folio(doc), owed, "Cash", "UT 91C")
				self.assertEqual((back(name), round(api._checkout_projection([name])[name].due, 2)), ((0, 0, 0), 0))
				frappe.db.rollback(save_point="ut_91c")

	def test_a_charge_split_in_parts_and_taken_off_goes_back_whole(self):
		"""Split, the line keeps only its part and nothing on it says it was 80: 50 went back, and 30 of what the platform
		charged was not put on the bill (92B)."""
		for off, owed in (((50, 30), 80), ((30,), 30), ((), 0)):
			with self.subTest(off=off):
				frappe.db.savepoint("ut_92b")
				name = self.sold()
				self.change(name, 3, 80)
				self.pay(name, 80)
				whole = party_lines(name)[0]
				api.split_folio_charge(whole.folio, whole.row, split_folio(name, "Extra"), amount=30)
				for x in party_lines(name):
					if x.amount in off:
						api.void_folio_charge(x.folio, x.row, reason="UT 92B")
				self.assertEqual(cp.party_back([name]), {name: owed} if owed else {})
				frappe.local.document_cache = {}
				self.assertEqual(api.reservation_detail(name)["collection"]["refund"], owed)
				self.assertEqual(cp._platform_line(frappe.get_doc("Reservation", name)), 180)
				frappe.db.rollback(save_point="ut_92b")

	def test_who_may_not_bill_does_not_see_it_nor_charge_it(self):
		name = self.sold()
		manager = ensure_user("ut.party.revenue@test.local", ["Revenue Manager"])
		frappe.set_user(manager)  # nosemgrep: frappe-setuser -- the role under test
		try:
			self.assertIsNone(party_change.party_preview(name, 3)["extra"])
			self.assertRaises(frappe.PermissionError, party_change.change_party, name, 3, expected_total=180,
			                  extra_amount=80, expected_extra=0)
		finally:
			frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- back to the fixture user
		for bad in ("-1", "x", "nan"):
			self.assertRaises(frappe.ValidationError, self.change, name, 3, bad)
		direct = make_reservation(PROP, self.dbl, d(20), d(22), room=self.d1, auto_price=1).name
		self.assertIsNone(self.seen(direct, 1)["extra"])
