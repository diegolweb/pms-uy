"""The total of a booking set by hand before check-in (HR-438).

What the hotel types is what the guest pays, tax included: the booking's
total, the sum of its nights, what the desk and the booking page ask for and
what the folio bills are all that figure. An open payment link is annulled
with it, a platform's change keeps it or puts its own price back, and what
the total cannot replace (money already paid, a platform that collects, a
night on the bill) is refused without touching the booking."""

from __future__ import annotations

from unittest.mock import patch

import frappe
from frappe.utils import CallbackManager, add_days, getdate, nowdate

from kamra import api, localization, payments, public_api
from kamra import channel_manager as cm
from kamra.channels import channex
from kamra.folio import _recalculate, open_folio, post_room_night
from kamra.tests.audit_fixtures import (AuditTestCase, d, ensure_user, make_property, make_reservation, make_room,
                                        make_room_type)
from kamra.tests.test_public_booking_payment import PROP as WEB_PROP
from kamra.tests.test_public_booking_payment import WebDepositCase

PROP = "UT HR438 Total"


def set_total(name: str, total, **kw) -> dict:
	"""What the page does: look at the preview, then save with the total it showed."""
	seen = api.stay_total_preview(name, total)["current_amount"]
	return api.set_stay_total(name, total, seen_total=seen, **kw)


def billed(name: str) -> float:
	"""What the guest folio will hold at check-out."""
	return round(float(api._checkout_projection([name])[name].total), 2)


def nights_sum(res) -> float:
	return round(sum(float(r.rate) * (1 + float(r.gst_rate or 0) / 100) for r in res.night_rates), 2)


def snapshot(name: str) -> tuple:
	res = frappe.get_doc("Reservation", name)
	return (res.amount_after_tax, res.amount_before_tax, res.tax_amount, res.auto_price, res.advance_due,
	        res.ota_replaced_total, [(str(r.stay_date), r.rate, r.gst_rate) for r in res.night_rates])


class TestStayTotalAtTheDesk(AuditTestCase):
	properties = (PROP,)

	def setUp(self):
		super().setUp()
		frappe.local.lang = "en"
		make_property(PROP, deposit_pct=100, cleaning_fee=0)
		self.rt = make_room_type(PROP, "H438", base_price=500)
		for number in ("438", "439"):
			make_room(PROP, self.rt, number)

	def whole_price(self, total: float, nights: int):
		"""A direct booking priced as a whole, as a typed amount or an import leaves it."""
		res = make_reservation(PROP, self.rt, d(20), d(20 + nights), auto_price=0, amount_after_tax=total)
		cm.lock_channel_rates(res, total)
		res.save(ignore_permissions=True)
		return res

	def test_the_typed_total_is_the_total_the_nights_the_deposit_and_the_bill(self):
		res = self.whole_price(1810, 12)
		was = snapshot(res.name)
		frappe.set_user(ensure_user("ut.hr438.rates@test.local", ["Revenue Manager"]))  # nosemgrep: frappe-setuser -- the role under test
		shown = api.stay_total_preview(res.name, "1720")
		self.assertEqual(snapshot(res.name), was)  # the preview writes nothing
		self.assertEqual((shown["current_amount"], shown["new_amount"], shown["difference"]), (1810.0, 1720.0, -90.0))
		self.assertEqual((shown["paid"], shown["new_balance"]), (0.0, 1720.0))
		out = api.set_stay_total(res.name, 1720, seen_total=shown["current_amount"], reason="Repeat guest")
		frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- back to the fixture user
		self.assertEqual((out["previous_amount"], out["amount_after_tax"]), (1810.0, 1720.0))
		res = frappe.get_doc("Reservation", res.name)
		self.assertEqual((res.amount_after_tax, res.auto_price, nights_sum(res)), (1720.0, 0, 1720.0))
		self.assertEqual([n["rate"] for n in shown["nights"]], [r.rate for r in res.night_rates])
		self.assertEqual(api._deposit_state(res)["due"], 1720.0)
		self.assertEqual(out["deposit"]["due"], 1720.0)
		self.assertEqual(billed(res.name), 1720.0)
		self.assertTrue(frappe.db.exists("Comment", {
			"reference_name": res.name, "content": ("like", "Total changed from%Reason: Repeat guest%")}))

	def refuse(self, name: str, total, exc, text: str, seen=None):
		was = snapshot(name)
		with self.assertRaisesRegex(exc, text):
			api.set_stay_total(name, total, seen_total=was[0] if seen is None else seen)
		self.assertEqual(snapshot(name), was)

	def test_what_it_refuses_leaves_the_booking_as_it_was(self):
		res = self.whole_price(1000, 2)
		self.refuse(res.name, 900, api.PriceConfirmationRequired, "not the", seen=1100)
		frappe.set_user(ensure_user("ut.hr438.desk@test.local", ["Front Desk"]))  # nosemgrep: frappe-setuser -- the role under test
		self.refuse(res.name, 900, frappe.PermissionError, "Revenue Manager or Hotel Admin")
		frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- back to the fixture user
		for collect, text in (("OTA", "collects the money"), ("Virtual card", "virtual card")):
			frappe.db.set_value("Reservation", res.name, {"ota_collect": collect, "channel": "Booking.com"})
			self.refuse(res.name, 900, frappe.ValidationError, text)
		frappe.db.set_value("Reservation", res.name, {"ota_collect": None, "channel": None})
		api.record_advance(res.name, 500, "Cash", reference="UT HR438")
		self.refuse(res.name, 499.99, frappe.ValidationError, "already paid")
		post_room_night(frappe.get_doc("Reservation", res.name), res.check_in_date)
		self.refuse(res.name, 900, frappe.ValidationError, "already on the bill")

	def test_under_a_cent_is_not_a_balance_and_the_totals_keep_it(self):
		# (net, tax in %, paid, what the bill adds up to, the balance)
		for net, gst, paid, total, balance in ((1545.45, 10, 1700, 1699.995, 0), (1454.55, 10, 1600, 1600.005, 0),
		                                       (1700.01, 0, 1700, 1700.01, 0.01), (1699.99, 0, 1700, 1699.99, -0.01)):
			with self.subTest(total=total, paid=paid):
				folio = frappe.get_doc({"doctype": "Folio", "charges": [{"amount": net, "gst_rate": gst}],
				                        "payments": [{"amount": paid}]})
				_recalculate(folio)
				self.assertEqual(folio.balance, balance)
				self.assertEqual((folio.charges_total, folio.grand_total, folio.payments_total), (net, total, paid))
				self.assertEqual(folio.tax_total, round(total - net, 3))
				self.assertEqual(folio.charges[0].total, total)


class TestStayTotalOnAPlatformBooking(AuditTestCase):
	properties = (PROP,)

	def setUp(self):
		super().setUp()
		frappe.local.lang = "en"
		make_property(PROP, deposit_pct=100, cleaning_fee=0)
		self.currency = frappe.db.get_value("Property", PROP, "currency")
		self.rt = make_room_type(PROP, "H438", base_price=500)
		make_room(PROP, self.rt, "438")
		self.conn = frappe.get_doc({"doctype": "Channel Manager Connection", "property": PROP,
			"provider": "AioSell", "active": 1, "external_property_id": "hr438"}).insert(ignore_permissions=True)
		frappe.get_doc({"doctype": "Channel Room Mapping", "connection": self.conn.name,
			"room_type": self.rt, "external_room_id": "h438"}).insert(ignore_permissions=True)
		self.ref = "H438-" + frappe.generate_hash(length=8)

	def revision(self, status: str, nights=2, rate=500, collect="property", phone="+59899438001"):
		"""A Booking.com revision through the channel path; the reservation after it."""
		ci = add_days(getdate(nowdate()), 30)
		amount = f"{rate * nights:.2f}"
		rev = {"id": "rev-" + frappe.generate_hash(length=8), "ota_reservation_code": self.ref,
			"ota_name": "Booking.com", "status": status, "amount": amount, "currency": self.currency,
			"payment_collect": collect, "payment_type": "credit_card",
			"customer": {"name": "UT", "surname": "Total", "phone": phone},
			"rooms": [{"checkin_date": str(ci), "checkout_date": str(add_days(ci, nights)),
			           "room_type_id": "h438", "rate_plan_id": "rp", "amount": amount,
			           "days": {str(add_days(ci, i)): f"{rate:.2f}" for i in range(nights)},
			           "occupancy": {"adults": 2, "children": 0}}]}
		for e in channex.revision_events(rev):
			out = cm._apply_event(self.conn, e)
			self.assertIn(out["result"], ("booked", "modified"), out)
		return frappe.get_doc("Reservation", {"property": PROP, "ota_ref": self.ref})

	def told(self, name: str) -> tuple[int, int]:
		"""(bells, comments) that said the hotel's total was lost."""
		text = ("like", "%set by hand%no longer valid%")
		return (frappe.db.count("Kamra Notification", {"reference_name": name, "subject": text}),
		        frappe.db.count("Comment", {"reference_name": name, "content": text}))

	def test_a_change_of_the_platform_keeps_the_total_or_puts_its_own_back(self):
		name = self.revision("new").name
		self.assertEqual(set_total(name, 900)["amount_after_tax"], 900.0)
		self.assertEqual(frappe.db.get_value("Reservation", name, "ota_replaced_total"), 1000.0)

		# the same price and dates (the guest changed the phone): the hotel's total stays
		res = self.revision("modified", phone="+59899438002")
		self.assertEqual((res.amount_after_tax, nights_sum(res), res.auto_price), (900.0, 900.0, 0))
		set_total(name, 850)  # a second change by hand still remembers the platform's total
		res = self.revision("modified")
		self.assertEqual((res.amount_after_tax, res.ota_replaced_total), (850.0, 1000.0))
		self.assertEqual(self.told(name), (0, 0))

		# another price, other dates, or the platform collecting: the platform's, and it says so
		for i, (change, total) in enumerate((({"rate": 550}, 1100.0), ({"rate": 550, "nights": 3}, 1650.0),
		                                     ({"rate": 550, "nights": 3, "collect": "ota"}, 1650.0)), start=1):
			set_total(name, 800)
			res = self.revision("modified", **change)
			self.assertEqual((res.amount_after_tax, nights_sum(res), res.ota_replaced_total), (total, total, 0.0))
			self.assertEqual(self.told(name), (i, i))

	def test_the_same_price_lowered_on_the_platform_too_says_nothing(self):
		name = self.revision("new").name
		set_total(name, 900)
		res = self.revision("modified", rate=450)
		self.assertEqual((res.amount_after_tax, res.ota_replaced_total), (900.0, 0.0))
		self.assertEqual(self.told(name), (0, 0))


class TestStayTotalOnAWebBooking(WebDepositCase):
	def test_what_the_booking_page_asks_for_follows_the_total(self):
		for mode, share in (("Full online", 1.0), ("Advance percent", 0.5)):
			with self.subTest(mode=mode):
				frappe.db.set_value("Property", WEB_PROP, "advance_percent", 50)
				self.mode(mode)
				out = self.book()
				self.assertEqual(out["amount_after_tax"], 3000.0)
				self.assertEqual(out["advance_due"], 3000 * share)
				set_total(out["reservation"], 2400)
				page = public_api.booking_status(out["status_token"])
				self.assertEqual((page["amount_after_tax"], page["advance_due"]), (2400.0, 2400 * share))

	def test_a_voucher_stays_as_it_is_and_the_bill_is_the_new_total(self):
		frappe.get_doc({"doctype": "Discount Voucher", "property": WEB_PROP, "voucher_code": "UT438",
			"discount_type": "Percent", "value": 10, "min_nights": 1, "max_uses": 0}).insert(ignore_permissions=True)
		name = self.book(voucher_code="UT438")["reservation"]
		res = frappe.get_doc("Reservation", name)
		self.assertEqual((res.amount_after_tax, res.discount_amount), (2700.0, 300.0))
		open_folio(res)  # the voucher's line is on the folio from here on
		set_total(name, 2400)
		res = frappe.get_doc("Reservation", name)
		self.assertEqual((res.amount_after_tax, res.discount_amount, nights_sum(res)), (2400.0, 300.0, 2700.0))
		self.assertEqual(billed(name), 2400.0)

	def linked(self) -> tuple[str, str]:
		"""A web booking held for its first night with a live link; (reservation, link)."""
		self.gateway(test_mode=0, key_id="ut_key", key_secret="ut-not-a-secret")
		with patch.object(localization, "create_gateway_link",
		                  return_value=("st_1", "https://pay.example.test/st_1")):
			name = self.book()["reservation"]
		self.assertEqual(frappe.db.get_value(payments.RECORD, {"link_id": "st_1"}, "state"), "Open")
		return name, "st_1"

	def test_the_open_link_is_annulled(self):
		name, link = self.linked()
		self.assertEqual([r["link_id"] for r in api.stay_total_preview(name, 2400)["links"]], [link])
		with patch.object(localization, "cancel_gateway_link", return_value={}) as cancelled:
			out = set_total(name, 2400)
		self.assertEqual([c.args[2] for c in cancelled.call_args_list], [link])
		self.assertEqual(out["annulled"], [1000.0])
		self.assertEqual(frappe.db.get_value(payments.RECORD, {"link_id": link}, "state"), "Annulled")
		self.assertFalse(frappe.db.get_value("Folio", self.folio(name), "payment_link_id"))
		self.assertEqual((out["deposit"]["link_url"], out["deposit"]["due"]), (None, 800.0))

	def test_a_link_that_was_already_paid_changes_nothing(self):
		name, _link = self.linked()
		was = snapshot(name)
		frappe.db.savepoint("ut_hr438")
		with patch.object(frappe.local.db, "after_rollback", CallbackManager()), \
				patch.object(localization, "cancel_gateway_link", side_effect=payments.LinkAlreadyPaid("paid")), \
				self.assertRaisesRegex(payments.LinkAlreadyPaid, "the price was not changed"):
			set_total(name, 2400)
		frappe.db.rollback(save_point="ut_hr438")  # what the refused request does
		self.assertEqual(snapshot(name), was)
