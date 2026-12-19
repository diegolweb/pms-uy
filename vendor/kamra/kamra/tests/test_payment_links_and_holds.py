# A payment link and the booking it is for: a payment in review does not lengthen
# a hold, the time of a link counts from when the hotel sends it, one that is released takes its link with it,
# and a booking that changes annuls a link for another amount.

from unittest.mock import patch

import frappe
from frappe.utils import CallbackManager, add_to_date, get_datetime, now_datetime, nowdate

from kamra import api, ledger, link_watch, localization, payments, public_api, reservation_state, settings, whatsapp
from kamra.folio import open_folio, open_group_folio
from kamra.reservation_state import expire_holds
from kamra.tests.audit_fixtures import d, make_room
from kamra.tests.test_bill_settlement import _corp
from kamra.tests.test_public_booking_payment import PROP, WebDepositCase


class LinkCase(WebDepositCase):
	"""A web booking held for its deposit, with one open link on a gateway that
	can tell how it stands and annul it."""

	def setUp(self):
		super().setUp()
		self.gateway(test_mode=0, key_id="ut_key", key_secret="ut-not-a-secret")
		self.live = {"status": "pending", "reference": None, "pending_since": None}
		self.cancelled = []

		def cancel(pack, settings, link_id):
			if isinstance(self.live, dict) and self.live["status"] == "paid":
				raise payments.LinkAlreadyPaid("paid")
			if self.live is None:
				frappe.throw("The gateway does not answer.")
			self.cancelled.append(link_id)
			return {}

		for name, value in (("create_gateway_link", {"return_value": ("lh_1", "https://pay.example.test/lh_1")}),
		                    ("gateway_cancels_links", {"return_value": True}),
		                    ("gateway_tells_link_status", {"return_value": True}),
		                    ("gateway_link_status", {"side_effect": lambda *a: self.live}),
		                    ("cancel_gateway_link", {"side_effect": cancel})):
			p = patch.object(localization, name, **value)
			p.start()
			self.addCleanup(p.stop)
		self.booked = self.book()
		self.name = self.booked["reservation"]

	def field(self, name):
		return frappe.db.get_value("Reservation", self.name, name)

	def link_state(self):
		return frappe.db.get_value(payments.RECORD, {"link_id": "lh_1"}, "state")

	def lapse(self, minutes=1):
		frappe.db.set_value("Reservation", self.name, "hold_expires_on",
		                    add_to_date(now_datetime(), minutes=-minutes))

	def bells(self):
		return frappe.db.count("Kamra Notification", {"reference_name": self.name, "subject": ("like", f"{self.name}:%")})


class TestACompanyOnCreditTakesTheStay(LinkCase):  # HR-498
	def company(self, *rules):
		return api.change_stay_company(self.name, "UT his employer pays", company=_corp("UT Links Corp", 1, rules=rules))

	def test_it_pays_all_of_it_the_link_is_annulled_and_the_booking_confirmed(self):
		with patch("kamra.kamra.doctype.reservation.reservation.Reservation._notify_confirmed") as told:
			out = self.company("Room")
		self.assertEqual((self.field("status"), self.field("hold_expires_on")), ("Confirmed", None))
		self.assertEqual(told.call_count, 1)
		self.assertEqual((self.cancelled, self.link_state()), (["lh_1"], "Annulled"))
		self.assertIn("annulled", out["link_notice"])

	def test_one_that_leaves_the_guest_more_than_the_link_asks_changes_nothing(self):
		out = self.company("Laundry")
		self.assertEqual((self.field("status"), self.cancelled, self.link_state()), ("Pending Payment", [], "Open"))
		self.assertIsNone(out["link_notice"])


class TestAHoldWaitsForItsPayment(LinkCase):
	def in_review(self, days=0.0):
		from datetime import UTC, datetime, timedelta
		self.live["pending_since"] = (datetime.now(UTC) - timedelta(days=days)).isoformat()

	def test_a_payment_in_review_does_not_lengthen_the_hold(self):
		self.in_review()
		frappe.db.set_value("Reservation", self.name, "hold_expires_on", add_to_date(now_datetime(), minutes=5))
		until, bells = self.field("hold_expires_on"), self.bells()
		expire_holds()
		self.assertEqual((self.field("status"), self.field("hold_expires_on")), ("Pending Payment", until))
		with self.assertRaisesRegex(frappe.ValidationError, "already being processed"):
			public_api.booking_payment_link(self.booked["status_token"])
		self.lapse()
		with patch("frappe.get_hooks", wraps=frappe.get_hooks) as hooks:
			expire_holds()
		# released at once, its payment cancelled with the link, the desk and the guest told
		self.assertEqual((self.field("status"), self.cancelled, self.link_state()), ("Cancelled", ["lh_1"], "Annulled"))
		self.assertEqual(self.bells(), bells + 1)
		self.assertIn("kamra_hold_released_in_review", [c.args[0] for c in hooks.call_args_list if c.args])

	def test_a_payment_approved_as_it_was_being_released_keeps_the_booking(self):
		self.in_review()
		self.lapse()
		with patch.object(localization, "cancel_gateway_link", side_effect=payments.LinkAlreadyPaid("paid")):
			expire_holds()
		self.assertEqual(self.field("status"), "Pending Payment")

	def test_a_hold_nobody_paid_is_released_with_its_link_and_no_bell(self):
		self.lapse()
		bells = self.bells()
		expire_holds()
		self.assertEqual((self.field("status"), self.link_state()), ("Cancelled", "Annulled"))
		self.assertEqual(self.bells(), bells)

	def test_a_paid_link_whose_money_is_on_its_way_is_never_released(self):
		self.live["status"] = "paid"
		bells, key = self.bells(), f"kamra_paid_without_event:{self.name}"
		self.addCleanup(frappe.cache.delete_value, key)
		frappe.cache.delete_value(key)
		self.lapse(minutes=600)
		expire_holds()
		self.assertEqual((self.field("status"), self.bells()), ("Pending Payment", bells))
		# its event does not come: the desk is told, once
		frappe.cache.set_value(key, {"told": 0, "since": str(add_to_date(
			now_datetime(), minutes=-reservation_state.PAID_WITHOUT_EVENT_MINUTES - 1))}, expires_in_sec=600)
		for _run in range(2):
			self.lapse()
			expire_holds()
			self.assertEqual((self.field("status"), self.bells()), ("Pending Payment", bells + 1))

	def test_a_gateway_that_does_not_answer_gets_an_hour(self):
		self.live = None
		self.lapse()
		expire_holds()
		self.assertEqual(self.field("status"), "Pending Payment")
		self.lapse(minutes=reservation_state.SILENT_GATEWAY_MINUTES + 1)
		expire_holds()
		self.assertEqual(self.field("status"), "Cancelled")


class TestTheTimeCountsFromWhenTheLinkIsSent(LinkCase):
	"""A booking the desk took, whose guest pays with a link the desk sends."""

	def setUp(self):
		super().setUp()
		settings.write_kv(PROP, "desk_hold_minutes", 1440)
		settings.write_kv(PROP, "hold_unpaid_desk_bookings", 1)
		settings.clear_cache(PROP)
		self.addCleanup(settings.clear_cache, PROP)
		self.name = api.create_booking(PROP, self.rt, d(30), d(32), "UT Desk Link", phone="+910000045601")["reservation"]
		self.made = 0

		def make(*args, **kw):
			self.made += 1
			return f"dl_{self.made}", f"https://pay.example.test/dl_{self.made}"

		self.extended = []
		for name, effect in (("create_gateway_link", make),
		                     ("extend_gateway_link", lambda pack, conf, link_id, end: self.extended.append(link_id) or True)):
			p = patch.object(localization, name, side_effect=effect)
			p.start()
			self.addCleanup(p.stop)

	def later(self, hours):
		p = patch("frappe.utils.now_datetime", return_value=add_to_date(now_datetime(), hours=hours))
		q = patch("kamra.link_watch.now_datetime", return_value=add_to_date(now_datetime(), hours=hours))
		p.start()
		q.start()
		return lambda: (p.stop(), q.stop())

	def run_at(self, hours):
		back = self.later(hours)
		try:
			expire_holds()
			link_watch.run()
		finally:
			back()

	def hours_left(self):
		until = self.field("hold_expires_on")
		return until and round((get_datetime(until) - now_datetime()).total_seconds() / 3600, 1)

	def test_a_booking_nobody_sent_a_link_is_never_released_and_the_desk_is_told(self):
		self.assertEqual((self.field("status"), self.field("hold_expires_on")), ("Pending Payment", None))
		bells = self.bells()
		self.run_at(1)
		self.assertEqual(self.bells(), bells)
		self.run_at(2.1)
		self.run_at(3)
		self.assertEqual(self.bells(), bells + 1)
		self.run_at(27)
		self.run_at(200)
		self.assertEqual((self.field("status"), self.bells()), ("Pending Payment", bells + 3))
		# making the link is not sending it
		api.deposit_payment_link(self.name)
		self.run_at(300)
		self.assertEqual((self.field("status"), self.field("hold_expires_on")), ("Pending Payment", None))

	def test_its_24_hours_start_when_the_link_is_sent(self):
		link = api.deposit_payment_link(self.name)
		# made this morning, sent in the evening
		frappe.db.set_value(payments.RECORD, {"link_id": link["link_id"]}, "creation",
		                    add_to_date(now_datetime(), hours=-9), update_modified=False)
		api.payment_link_sent(link["link_id"])
		self.assertEqual((self.hours_left(), self.extended), (24.0, [link["link_id"]]))
		ends = frappe.db.get_value(payments.RECORD, {"link_id": link["link_id"]}, "expires_at")
		self.assertAlmostEqual((get_datetime(ends) - now_datetime()).total_seconds() / 3600, 24, delta=0.1)
		# the same link sent again gives no more time
		frappe.db.set_value("Reservation", self.name, "hold_expires_on", add_to_date(now_datetime(), hours=3))
		api.payment_link_sent(link["link_id"])
		self.assertEqual(self.hours_left(), 3.0)
		# a new one does, once sent: until then the clock is stopped
		new = api.deposit_payment_link(self.name)
		self.assertIsNone(self.hours_left())
		api.payment_link_sent(new["link_id"])
		self.assertEqual(self.hours_left(), 24.0)
		self.run_at(25)
		self.assertEqual(self.field("status"), "Cancelled")

	def test_a_whatsapp_message_that_did_not_go_out_starts_nothing(self):
		open_folio(frappe.get_doc("Reservation", self.name))
		conn = frappe._dict(tpl_payment_request="pay", phone_number="+910000045600")
		with patch.object(whatsapp, "_conn", return_value=conn), patch.object(whatsapp, "_log"), \
				patch.object(whatsapp, "_post_graph", return_value=(False, "template rejected")) as post:
			out = whatsapp.send_payment_request(self.name, 100)
			self.assertEqual((out["sent"], bool(out["payment_link"]), self.hours_left()), (False, True, None))
			post.return_value = (True, "wamid.ut")
			whatsapp.send_payment_request(self.name, 100)
		self.assertEqual(self.hours_left(), 24.0)

	def test_a_sent_link_that_is_annulled_stops_the_clock(self):
		link = api.deposit_payment_link(self.name)
		api.payment_link_sent(link["link_id"])
		api.annul_payment_link(link["link_id"])
		bells = self.bells()
		self.run_at(48)
		self.assertEqual((self.field("status"), self.bells()), ("Pending Payment", bells + 1))

	def test_a_platforms_booking_is_never_released_and_its_lapsed_link_rings_once(self):
		frappe.db.set_value("Reservation", self.name, {
			"status": "Confirmed", "source": "OTA", "channel": "Booking.com", "ota_collect": "Hotel",
			"link_reminder_on": None})
		link = api.deposit_payment_link(self.name)
		api.payment_link_sent(link["link_id"])
		self.assertIsNone(self.field("hold_expires_on"))
		bells = self.bells()
		self.live["status"] = "expired"
		self.live["pending_since"] = "2031-03-12T12:00:00Z"
		self.run_at(25)
		self.assertEqual(self.bells(), bells)  # its payment is in review
		self.live["pending_since"] = None
		for hours in (26, 27, 24 * 20):
			self.run_at(hours)
			self.assertEqual((self.field("status"), self.bells()), ("Confirmed", bells + 1))

	def test_the_booking_screen_offers_other_dates_while_it_waits(self):
		self.assertEqual(self.field("status"), "Pending Payment")
		self.assertTrue(api.reservation_detail(self.name)["actions"]["can_amend"])
		link = api.deposit_payment_link(self.name, amount=float(self.field("amount_after_tax")))
		api.amend_stay(self.name, d(30), d(33), confirm_price=1)
		self.assertEqual(frappe.db.get_value(payments.RECORD, {"link_id": link["link_id"]}, ["state", "outdated"]),
		                 ("Annulled", 1))
		# amend_stay refuses a held one: the screen does not offer it
		frappe.db.set_value("Reservation", self.name, "status", "Held")
		self.assertFalse(api.reservation_detail(self.name)["actions"]["can_amend"])

	def test_several_rooms_taken_at_the_desk_wait_as_one_does(self):
		rooms = [{"room_type": self.rt, "count": 2, "adults": 2}]
		group = api.create_group_booking(PROP, "UT Family", d(40), d(42), rooms, guest_name="UT Family",
		                                 phone="+910000045602")
		self.assertEqual(len(group["created"]), 2, group["skipped"])
		for self.name in group["created"]:
			self.assertEqual((self.field("status"), self.field("hold_expires_on")), ("Pending Payment", None))
		# the group's screen counts them, their money too, and they can be named
		detail = api.group_detail(group["group_booking"])
		self.assertEqual(detail["group"]["rooms_total"], 2)
		self.assertGreater(detail["money"]["booked"], 0)
		self.assertEqual(detail["money"]["booked"], round(sum(r["amount"] for r in detail["rooming_list"]), 2))
		named = api.set_rooming_names(group["group_booking"], [
			{"reservation": self.name, "guest_name": "UT Second Room"}])["results"]
		self.assertEqual([(x["reservation"], x.get("guest_name")) for x in named], [(self.name, "UT Second Room")], named)
		# unpaid, the whole group still moves to other dates
		moved = api.group_amend_dates(group["group_booking"], d(41), d(43), confirm_price=1)["results"]
		self.assertEqual([x.get("amended") for x in moved], [1, 1], moved)
		self.assertEqual({str(frappe.db.get_value("Reservation", r, "check_in_date")) for r in group["created"]}, {d(41)})
		link = api.deposit_payment_link(self.name)
		api.payment_link_sent(link["link_id"])
		self.run_at(25)
		self.assertEqual([frappe.db.get_value("Reservation", r, "status") for r in group["created"]],
		                 ["Pending Payment", "Cancelled"])
		# the desk cancels what is left of the group, paid or not
		api.group_cancel(group["group_booking"], waive_fee=1)
		self.assertEqual(frappe.db.get_value("Group Booking", group["group_booking"], "status"), "Cancelled")


	def three_rooms(self):
		"""Three rooms of one group waiting, each with its own link sent; (group, rooms, what each was asked)."""
		make_room(PROP, self.rt, "UT-W3")
		out = api.create_group_booking(PROP, "UT Three", d(50), d(52), [{"room_type": self.rt, "count": 3, "adults": 2}],
		                               guest_name="UT Three", phone="+910000045603")
		rooms = out["created"]
		self.assertEqual(len(rooms), 3, out["skipped"])
		asked = [api.reservation_detail(r)["deposit"]["due"] for r in rooms]
		self.assertGreater(min(asked), 0)
		self.links = {r: api.deposit_payment_link(r)["link_id"] for r in rooms}
		for link in self.links.values():
			api.payment_link_sent(link)
		return out["group_booking"], rooms, asked

	def states(self, rooms):
		return [frappe.db.get_value("Reservation", r, "status") for r in rooms]

	def link_states(self, rooms):
		return [frappe.db.get_value(payments.RECORD, {"link_id": self.links[r]}, "state") for r in rooms]

	def test_money_on_the_group_bill_is_every_room_s(self):  # HR-452
		group, rooms, asked = self.three_rooms()
		bill = api.group_master_folio(group)["folio"]
		api.add_folio_payment(bill, "Card", asked[0], kind="Advance")  # one room's worth, of all three
		self.assertEqual(self.states(rooms), ["Pending Payment"] * 3)
		self.assertEqual([frappe.db.get_value("Reservation", r, "advance_paid") for r in rooms], [0, 0, 0])
		self.assertEqual([api.reservation_detail(r)["group_paid"] for r in rooms], [asked[0]] * 3)
		self.run_at(25)
		self.assertEqual(self.states(rooms), ["Pending Payment"] * 3)  # none is released with the group's money there
		for self.name in rooms:
			self.assertEqual(self.bells(), 1)
		api.add_folio_payment(bill, "Card", sum(asked) - asked[0])
		self.assertEqual(self.states(rooms), ["Confirmed"] * 3)
		self.assertEqual(self.link_states(rooms), ["Annulled"] * 3)
		self.run_at(24 * 5)
		self.assertEqual(self.states(rooms), ["Confirmed"] * 3)
		# given back, it leaves no room's own advance touched
		api.refund_folio_payment(bill, asked[0], "Card", "UT change of plans")
		self.assertEqual([frappe.db.get_value("Reservation", r, "advance_paid") for r in rooms], [0, 0, 0])

	def test_a_room_that_pays_its_own_leaves_the_rest_to_the_group(self):  # HR-452
		group, rooms, asked = self.three_rooms()
		bill = api.group_master_folio(group)["folio"]
		payments.settle_payment_link(bill, "lh_group", sum(asked[:2]))  # a link paid on the group's bill, too
		self.assertEqual(self.states(rooms), ["Pending Payment"] * 3)
		payments.settle_payment_link(self.folio(rooms[2]), self.links[rooms[2]], asked[2])
		self.assertEqual(self.states(rooms), ["Pending Payment"] * 2 + ["Confirmed"])
		expire_holds()
		self.assertEqual(self.states(rooms), ["Confirmed"] * 3)
		self.assertEqual(self.link_states(rooms), ["Annulled", "Annulled", "Paid"])


class TestMoneyOnTheBillOfAHold(LinkCase):
	"""The desk may take the booking's payment on its bill (the folio screen)
	instead of on the booking: it is the same money."""

	def setUp(self):
		super().setUp()
		self.due = self.booked["advance_due"]
		self.bill = self.folio(self.name)

	def pay(self, amount, mode="Card", **kw):
		return api.add_folio_payment(self.bill, mode, amount, **kw)

	def test_it_is_the_booking_s_payment_and_confirms_it(self):
		self.pay(self.due, idempotency_key="ut-bill-1")
		self.pay(self.due, idempotency_key="ut-bill-1")  # a double press
		self.assertEqual((self.field("status"), self.field("hold_expires_on")), ("Confirmed", None))
		self.assertAlmostEqual(self.field("advance_paid"), self.due)
		self.assertEqual(api.reservation_detail(self.name)["deposit"]["due"], 0)
		expire_holds()
		self.assertEqual(self.field("status"), "Confirmed")

	def test_in_another_currency_too_cents_short(self):
		frappe.get_doc({"doctype": "Exchange Rate", "property": frappe.db.get_value("Folio", self.bill, "property"),
		                "currency": "UYU", "rate_date": nowdate(), "buy_rate": 2, "sell_rate": 2.1}).insert(
			ignore_permissions=True)
		self.pay(round((self.due - 0.04) / 2, 2), "Cash", currency="UYU", kind="Advance")
		self.assertEqual(self.field("status"), "Confirmed")

	def test_a_part_is_counted_and_the_hold_is_kept_with_one_bell(self):
		self.pay(100)
		self.assertEqual((self.field("status"), self.field("advance_paid")), ("Pending Payment", 100))
		self.lapse()
		bells = self.bells()
		expire_holds()
		expire_holds()
		self.assertEqual((self.field("status"), self.link_state(), self.bells()), ("Pending Payment", "Open", bells + 1))
		self.pay(self.due - 100, "Cash")
		self.assertEqual(self.field("status"), "Confirmed")

	def test_the_bell_of_a_kept_hold_is_in_the_desk_s_language_and_its_amount_too(self):
		"""The job has no reader: the line is written in the desk's language (here Spanish), with its separators, not
		in the job's English ("₹100.00")."""
		from kamra.localization import money_text
		from kamra.panel_language import speaking
		frappe.db.set_value("Property", PROP, "booking_language", "es")
		frappe.clear_document_cache("Property", PROP)
		self.addCleanup(frappe.clear_document_cache, "Property", PROP)
		self.pay(100)
		self.lapse()
		before = set(frappe.get_all("Kamra Notification", {"reference_name": self.name}, pluck="name"))
		frappe.local.lang = "en"
		expire_holds()
		(bell,) = [n.subject for n in frappe.get_all("Kamra Notification", {"reference_name": self.name},
		                                             ["name", "subject"]) if n.name not in before]
		with speaking("es"):
			amount = money_text(PROP, 100)
		self.assertIn(",00", amount)
		self.assertEqual(bell, f"{self.name}: Se acabó el plazo para pagar, pero en su cuenta ya hay {amount}: no se "
		                       "canceló. Cobre lo que falta o confírmela.")

	def test_a_security_deposit_is_not_the_booking_s_payment(self):
		self.pay(self.due, kind="Security Deposit")
		self.assertEqual((self.field("status"), self.field("advance_paid")), ("Pending Payment", 0))

	def test_a_refund_leaves_the_books_even(self):
		self.pay(self.due)
		row = frappe.db.get_value("Folio Payment", {"parent": self.bill}, "name")
		api.refund_folio_payment(self.bill, reason="UT change of plans", payment_row=row)
		self.assertEqual((self.field("status"), self.field("advance_paid")), ("Confirmed", 0))
		self.assertEqual(frappe.db.get_value("Folio", self.bill, "balance"), 0)
		held = frappe.db.sql("select sum(credit - debit) from `tabFolio Ledger Entry` where folio = %s and ledger = 'Deposit'",
		                     self.bill)[0][0]
		self.assertAlmostEqual(held, 0)

	def test_a_part_given_back_lets_the_hold_lapse(self):
		self.pay(100)
		api.refund_folio_payment(self.bill, 100, "Cash", "UT change of plans")
		self.lapse()
		expire_holds()
		self.assertEqual((self.field("status"), self.field("advance_paid")), ("Cancelled", 0))


class TestABookingThatChangesAnnulsItsOldLink(LinkCase):
	def setUp(self):
		super().setUp()
		api.confirm_pending_reservation(self.name)
		self.total = float(self.field("amount_after_tax"))
		# what the desk sent: all that is left to pay
		frappe.db.set_value(payments.RECORD, {"link_id": "lh_1"}, "amount", self.total)

	def test_other_dates(self):
		out = api.amend_stay(self.name, self.ci, d(22), confirm_price=1)
		self.assertLess(out["amount_after_tax"], self.total)
		self.assertEqual((self.cancelled, self.link_state()), (["lh_1"], "Annulled"))
		self.assertIn("annulled", out["link_notice"])

	def test_other_night_prices(self):
		rows = [{"date": self.ci, "price": 700}]
		seen = api.stay_prices_preview(self.name, rows)["new_amount"]
		out = api.set_stay_prices(self.name, rows, expected_total=seen)
		self.assertEqual(self.link_state(), "Annulled")
		self.assertIn("annulled", out["link_notice"])

	def test_the_same_total_keeps_it(self):
		out = api.amend_stay(self.name, self.ci, self.co, confirm_price=1)
		self.assertEqual((self.cancelled, self.link_state(), out["link_notice"]), ([], "Open", None))

	def test_a_link_already_paid_undoes_the_desk_change(self):
		self.live["status"] = "paid"
		frappe.db.savepoint("ut_links")
		with patch.object(frappe.local.db, "after_rollback", CallbackManager()), \
				self.assertRaisesRegex(payments.LinkAlreadyPaid, "nothing was changed"):
			api.amend_stay(self.name, self.ci, d(22), confirm_price=1)
		frappe.db.rollback(save_point="ut_links")  # what the refused request does
		self.assertEqual(float(self.field("amount_after_tax")), self.total)

	def test_a_change_nobody_can_refuse_stands_and_the_desk_is_told(self):
		res = frappe.get_doc("Reservation", self.name)
		self.live = None
		bells = self.bells()
		out = payments.annul_outdated_links(res, self.total + 100)
		self.assertEqual(out["annulled"], [])
		self.assertEqual(out["notice"], None)  # it asks for what is left to pay: it is right
		frappe.db.set_value(payments.RECORD, {"link_id": "lh_1"}, "amount", self.total + 100)
		out = payments.annul_outdated_links(res, self.total + 100)
		self.assertIn("could not be annulled", out["notice"])
		self.assertEqual(self.bells(), bells + 1)

	def test_the_desk_cannot_send_a_link_for_more_than_is_left(self):
		with self.assertRaisesRegex(frappe.ValidationError, "left to pay"):
			api.deposit_payment_link(self.name, amount=self.total + 1)


class TestACancelledBookingLeavesNoLink(LinkCase):
	def setUp(self):
		super().setUp()
		api.confirm_pending_reservation(self.name)

	def test_the_desk_cancels(self):
		api.cancel_reservation(self.name)
		self.assertEqual((self.cancelled, self.link_state()), (["lh_1"], "Annulled"))

	def test_the_last_room_of_a_group_takes_the_link_of_its_bill(self):
		res = frappe.get_doc("Reservation", self.name)
		group = frappe.get_doc({"doctype": "Group Booking", "property": PROP, "group_name": "UT links",
		                        "check_in_date": res.check_in_date, "check_out_date": res.check_out_date})
		group.insert(ignore_permissions=True)
		other = frappe.copy_doc(res)
		other.update({"group_booking": group.name, "status": "Confirmed", "room": None})
		other.insert(ignore_permissions=True)
		res.db_set("group_booking", group.name)
		frappe.db.set_value(payments.RECORD, {"link_id": "lh_1"}, "folio", open_group_folio(group.name))
		api.cancel_reservation(other.name)
		self.assertEqual(self.link_state(), "Open")  # a room is still to pay
		api.cancel_reservation(self.name)
		self.assertEqual((self.cancelled, self.link_state()), (["lh_1"], "Annulled"))

	def test_one_already_paid_refuses_and_says_so(self):
		self.live = {"status": "paid", "reference": "pay_late", "pending_since": None}
		for state in ("Open", "Paid"):  # the second press finds the link marked as paid
			frappe.db.set_value(payments.RECORD, {"link_id": "lh_1"}, "state", state)
			frappe.db.savepoint("ut_cancel")
			with self.assertRaisesRegex(payments.LinkAlreadyPaid, "was not cancelled"):
				api.cancel_reservation(self.name)
			frappe.db.rollback(save_point="ut_cancel")

	def test_a_gateway_that_does_not_answer_never_keeps_it_alive(self):
		self.live = None
		bells = self.bells()
		api.cancel_reservation(self.name)
		self.assertEqual((self.field("status"), self.link_state(), self.bells()), ("Cancelled", "Open", bells + 1))


class TestWhatIsLeftToPay(LinkCase):
	"""stay_due before arrival: the booking's total and its real extras. What the
	bill holds of the stay itself is in the total and is not counted again."""

	def again(self, **kw):
		"""Another web booking, paid in full online; (reservation, what book answered)."""
		self.mode("Full online")
		booked = self.book(phone="919800031032", email="web-guest-2@example.com", **kw)
		return booked["reservation"], booked

	def voucher(self):
		frappe.get_doc({"doctype": "Discount Voucher", "property": PROP, "voucher_code": "UT444",
		                "discount_type": "Percent", "value": 10, "min_nights": 1, "max_uses": 0}).insert(
			ignore_permissions=True)

	def extra(self, name, amount=40):
		"""An extra the desk charges; what it comes to with its tax."""
		folio = self.folio(name)
		before = float(frappe.db.get_value("Folio", folio, "grand_total") or 0)
		api.add_folio_charge(folio, "Misc", "Airport transfer", amount)
		return round(float(frappe.db.get_value("Folio", folio, "grand_total")) - before, 2)

	def test_a_voucher_is_taken_off_once(self):
		self.voucher()
		name, booked = self.again(voucher_code="UT444")
		total = booked["amount_after_tax"]
		# the voucher goes on the bill with each night
		self.assertEqual(float(frappe.db.get_value("Folio", self.folio(name), "grand_total")), 0)
		self.assertEqual(api.stay_account(name), {"total": total, "paid": 0.0, "due": total})
		# the guest's page keeps the link it was given
		self.cancelled.clear()
		url = public_api.booking_payment_link(booked["status_token"])["payment_url"]
		self.assertEqual((url, self.cancelled), (booked["payment_url"], []))
		# and the desk can send one for the same total, as often as it needs
		for _again in range(2):
			self.assertEqual(api.deposit_payment_link(name, amount=total)["amount"], total)

	def test_cleaning_pets_and_the_nights_billed_ahead_are_in_the_total(self):
		frappe.db.set_value("Property", PROP, {"cleaning_fee": 50, "pets_allowed": 1, "pet_charge": 30,
		                                       "room_levy_percent": 10})
		frappe.clear_document_cache("Property", PROP)
		self.voucher()
		name, booked = self.again(voucher_code="UT444", pets=1)
		total = booked["amount_after_tax"]
		types = {c.charge_type for c in frappe.get_doc("Folio", self.folio(name)).charges}
		self.assertEqual(types, {"Cleaning Fee", "Pet Charge"})
		self.assertEqual(api.stay_due(name), total)
		self.assertEqual(len(ledger.force_advance_bill(name)["nights_posted"]), 3)
		self.assertEqual(api.stay_due(name), total)
		self.assertEqual(api.deposit_payment_link(name, amount=total)["amount"], total)
		extra = self.extra(name)
		self.assertEqual(api.stay_due(name), round(total + extra, 2))

	def test_an_extra_can_be_charged_by_link_also_when_the_platform_collects(self):
		name, booked = self.again()
		total, extra = booked["amount_after_tax"], self.extra(name)
		self.assertGreaterEqual(extra, 40)
		self.assertEqual(api.stay_due(name), round(total + extra, 2))
		frappe.db.set_value("Reservation", name, "ota_collect", "OTA")
		self.assertEqual(api.stay_account(name), {"total": round(total + extra, 2), "paid": total, "due": extra})
		self.assertEqual(api.deposit_payment_link(name, amount=extra)["amount"], extra)
		with self.assertRaisesRegex(frappe.ValidationError, "left to pay"):
			api.deposit_payment_link(name, amount=extra + 1)
		payments.settle_payment_link(self.folio(name), "lh_1", extra, reference="pay_extra")
		self.assertEqual(api.stay_due(name), 0.0)


class TestTheRefundCarriesItsPress(WebDepositCase):
	def test_the_provider_gets_the_key_of_the_press(self):
		self.gateway()
		out = self.book()
		folio = self.folio(out["reservation"])
		payments.settle_payment_link(folio, "lh_r", 100, reference="pay_r")
		seen = []

		class Provider:
			@staticmethod
			def refund(settings, *, reference, amount, reason, idempotency_key=None):
				seen.append(idempotency_key)
				return {"status": "pending"}

		with patch.object(localization, "_provider", return_value=Provider):
			payments.refund_via_gateway(folio, "pay_r", 30, "left early", idempotency_key=f"press-{folio}")
		self.assertEqual(seen, [f"press-{folio}"])


class TestTheWebsiteLinkGoesToTheHotelsPage(LinkCase):  # HR-478
	def test_the_deposit_link_asks_for_the_guest_page_and_keeps_its_end_and_hold(self):
		gateway = localization.create_gateway_link.call_args.kwargs
		hold = get_datetime(self.field("hold_expires_on"))
		self.assertIs(gateway["guest_page"], True)
		self.assertEqual(get_datetime(gateway["expires_at"]), hold)
		with patch.object(payments, "create_payment_link", wraps=payments.create_payment_link) as made:
			public_api._deposit_link(self.name, 100, None)
		kw = made.call_args.kwargs
		self.assertEqual((kw["guest_page"], kw["keep_hold"], kw["purpose"], get_datetime(kw["expires_at"])),
		                 (True, True, "Booking deposit", hold))


class TestMoneyThatCameInAnotherWayClosesTheLink(LinkCase):  # HR-478
	"""A payment on the booking's guest bill that did not come through its open
	link annuls that link (kamra.payments.on_folio_payment), after the commit."""

	JOB = "kamra.payments.close_links_paid_another_way"

	def setUp(self):
		super().setUp()
		self.bill = self.folio(self.name)
		self.jobs = []
		real = frappe.enqueue

		def enqueue(method, *a, **kw):
			if method != self.JOB:
				return real(method, *a, **kw)
			self.assertEqual((kw.pop("queue"), kw.pop("enqueue_after_commit")), ("short", True))
			self.jobs.append(kw)

		p = patch.object(frappe, "enqueue", side_effect=enqueue)
		p.start()
		self.addCleanup(p.stop)

	def run_jobs(self):
		jobs, self.jobs = self.jobs, []
		return [payments.close_links_paid_another_way(**kw) for kw in jobs]

	def test_the_desk_takes_the_deposit_and_the_link_is_annulled(self):
		api.record_advance(self.name, 100, "Card")
		self.assertEqual(self.run_jobs(), [["lh_1"]])
		self.assertEqual(frappe.db.get_value(payments.RECORD, {"link_id": "lh_1"}, "state"), "Annulled")
		self.assertEqual(self.cancelled, ["lh_1"])
		self.assertIsNone(frappe.db.get_value("Folio", self.bill, "payment_link_id"))

	def test_a_link_sent_after_the_payment_stays_open(self):
		api.record_advance(self.name, 100, "Card")
		with patch.object(localization, "create_gateway_link", return_value=("lh_2", "https://pay.example.test/lh_2")):
			payments.create_payment_link(self.bill, amount=50, keep_hold=True)
		self.cancelled.clear()  # lh_1, replaced by the new one
		self.run_jobs()
		self.assertEqual(frappe.db.get_value(payments.RECORD, {"link_id": "lh_2"}, "state"), "Open")
		self.assertEqual(self.cancelled, [])

	def test_the_link_s_own_payment_annuls_nothing(self):
		payments.settle_payment_link(self.bill, "lh_1", 100, reference="pay_ut_478")
		self.run_jobs()
		self.assertEqual((self.link_state(), self.cancelled), ("Paid", []))

	def test_a_refund_queues_nothing(self):
		api.add_folio_payment(self.bill, "Cash", 100)
		self.jobs.clear()
		api.refund_folio_payment(self.bill, 100, "Cash", "UT change of plans")
		self.assertEqual(self.jobs, [])

	def test_a_link_the_gateway_says_was_paid_rings_the_desk(self):
		self.live = {"status": "paid", "reference": "pay_late", "pending_since": None}
		bells = self.bells()
		api.record_advance(self.name, 100, "Card")
		self.assertEqual(self.run_jobs(), [[]])
		self.assertIn(self.link_state(), ("Open", "Paid"))
		self.assertEqual(frappe.db.count("Kamra Notification", {
			"reference_name": self.name, "module": "front-desk", "subject": ("like", f"{self.name}:%")}), 1)
		self.assertEqual(self.bells(), bells + 1)

	def test_a_stay_change_waiting_for_its_payment_keeps_its_link(self):
		# the guest pays the difference of new dates by its own link: money that
		# comes in another way never annuls it (that would expire the change)
		with patch.object(localization, "create_gateway_link", return_value=("lh_2", "https://pay.example.test/lh_2")):
			payments.create_payment_link(self.bill, amount=30, purpose=payments.STAY_CHANGE, keep_hold=True)
		frappe.db.set_value(payments.RECORD, {"link_id": "lh_1"}, "state", "Open")  # and the booking's, still out
		self.cancelled.clear()  # lh_1, replaced by the new one
		api.record_advance(self.name, 100, "Card")
		self.assertEqual(self.run_jobs(), [["lh_1"]])
		self.assertEqual((self.link_state(), self.cancelled), ("Annulled", ["lh_1"]))
		self.assertEqual(frappe.db.get_value(payments.RECORD, {"link_id": "lh_2"}, "state"), "Open")
		api.add_folio_payment(self.bill, "Cash", 20)
		self.assertEqual(self.jobs, [])  # only the change's link is left Open: nothing to queue
