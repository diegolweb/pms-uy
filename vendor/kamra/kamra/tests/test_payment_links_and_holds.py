# A payment link and the booking it is for: a payment in review does not lengthen
# a hold, the time of a link counts from when the hotel sends it, one that is released takes its link with it,
# and a booking that changes annuls a link for another amount.

from unittest.mock import patch

import frappe
from frappe.utils import CallbackManager, add_to_date, get_datetime, now_datetime

from kamra import api, ledger, link_watch, localization, payments, public_api, reservation_state, settings, whatsapp
from kamra.folio import open_folio
from kamra.reservation_state import expire_holds
from kamra.tests.audit_fixtures import d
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
		self.assertLess(float(frappe.db.get_value("Folio", self.folio(name), "grand_total")), 0)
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
		self.assertEqual(types, {"Discount", "Cleaning Fee", "Pet Charge"})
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
