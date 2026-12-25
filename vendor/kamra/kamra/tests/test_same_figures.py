# Copyright (c) 2026, HeyKoala and contributors
# For license information, please see license.txt

"""A booking's screens say the same money (HR lote 45): its two cards, the check-in,
the group's rooms in house and the extras chosen at booking. None of it changes
what is charged, nor what check-out asks for."""

from __future__ import annotations

import json

import frappe
from frappe.utils import flt

from kamra import api, books, channel_payments, checkin, checkout, ledger
from kamra.folio import open_folio, post_remaining_nights, post_room_night, target_folio, to_come_by_bill, void_charge
from kamra.tests.audit_fixtures import (
	TODAY,
	AuditTestCase,
	d,
	make_property,
	make_reservation,
	make_room,
	make_room_type,
)
from kamra.tests.test_bill_settlement import _corp

PROP = "UT Same Figures"
DAY = ("kamra.folio", "kamra.business_date", "kamra.ledger", "kamra.checkin", "kamra.api")


class SameFiguresTestCase(AuditTestCase):
	properties = (PROP,)

	def setUp(self):
		super().setUp()
		make_property(PROP, business_date=TODAY, deposit_pct=100, country="India")
		self.rt = make_room_type(PROP, "STD", base_price=1000)
		self.rooms = [make_room(PROP, self.rt, n) for n in ("101", "102")]
		self.at(d(0), *DAY)

	def group(self, **kw):
		out = api.create_group_booking(PROP, "UT Same Figures", d(0), d(2), [{"room_type": self.rt, "count": 2, "adults": 2}],
		                               guest_name="UT Same Figures", phone="+910000045701", **kw)
		self.g, (main, b) = out["group_booking"], out["created"]
		self.bill = api.group_master_folio(self.g)["folio"]
		for x in (main, b):
			if frappe.db.get_value("Reservation", x, "status") != "Confirmed":
				api.confirm_pending_reservation(x)
		return main, b

	def cost(self, name):
		return flt(frappe.db.get_value("Reservation", name, "amount_after_tax"))

	def over(self, *names):
		"""{booking: what its page says is to be given back}, and the manager's list says the same."""
		page = {n: flt((api.reservation_detail(n)["collection"] or {}).get("refund")) for n in names}
		rows = [r for r in channel_payments.to_collect(PROP)["rows"] if r["state"] == "refund"]
		self.assertEqual({r["name"]: r["amount"] for r in rows}, {n: x for n, x in page.items() if x})
		self.rows = rows
		return page

	def test_the_two_cards_received_the_same(self):  # L45-4
		main, b = self.group(master_index=0, master_pays="Room only")
		half = round(self.cost(b) / 2, 2)
		api.add_folio_payment(self.bill, "Card", half, kind="Advance")
		for x, paid, due in ((b, half, round(self.cost(b) - half, 2)), (main, 0.0, round(self.cost(main) + self.cost(b) - half, 2))):
			page = api.reservation_detail(x)
			self.assertEqual((page["money"]["paid"], page["deposit"]["paid"], page["deposit"]["due"]), (paid, paid, due))

	def test_what_a_group_has_over_is_told_once_where_it_was_paid(self):  # L45-3
		main, b = self.group(master_index=0, master_pays="Room only")
		own = open_folio(frappe.get_doc("Reservation", b))
		api.add_folio_payment(own, "Cash", 300, kind="Advance")  # its part, before the main room pays the rest
		api.record_advance(main, round(self.cost(main) + self.cost(b) - 300, 2), "Cash")
		self.assertEqual(self.over(main, b), {main: 0.0, b: 0.0})
		api.add_folio_payment(own, "Cash", 100, kind="Advance")
		self.assertEqual(self.over(main, b), {main: 0.0, b: 100.0})
		self.assertEqual(self.rows[0]["folio"], own)
		# it can be given back there, and then nothing is over nor owed
		api.refund_folio_payment(own, 100, "Cash", "UT over")
		self.assertEqual(self.over(main, b), {main: 0.0, b: 0.0})
		self.assertEqual([api.stay_due(x) for x in (main, b)], [0.0, 0.0])
		# the main room's own, on the main room
		api.add_folio_payment(open_folio(frappe.get_doc("Reservation", main)), "Cash", 50, kind="Advance")
		self.assertEqual(self.over(main, b), {main: 50.0, b: 0.0})

	def test_the_check_in_says_who_pays_the_rest(self):  # L45-5
		main, b = self.group(master_index=0, master_pays="Room only")
		api.add_folio_payment(self.bill, "Card", 500, kind="Advance")
		left = round(self.cost(b) - 500, 2)
		flow = checkin.checkin_flow(b)
		bill, dep = flow["billing"], flow["deposit"]
		self.assertEqual((bill["advance_paid"], bill["covered"], bill["balance_due"]), (500.0, left, 0.0))
		self.assertEqual(bill["covered_by"], {"reservation": main})
		self.assertEqual((dep["advance_due"], dep["satisfied"]), (0.0, True))  # the main room is asked for it
		flow = checkin.checkin_flow(main)
		self.assertEqual((flow["billing"]["balance_due"], flow["billing"]["for_others"]), (round(self.cost(main) + left, 2), left))
		self.assertEqual(flow["deposit"]["advance_due"], round(self.cost(main) + left, 2))

	def test_a_room_in_house_says_what_its_group_owes(self):  # L45-6
		main, b = self.group(master_index=0, master_pays="Room only")
		for x, room in ((main, self.rooms[0]), (b, self.rooms[1])):
			api.check_in(x, room=room)
		owes = round(self.cost(main) + self.cost(b), 2)
		from kamra.rooms import room_detail
		for x, room in ((main, self.rooms[0]), (b, self.rooms[1])):
			self.assertEqual(api.reservation_detail(x)["money"]["group_owes"], owes)
			self.assertEqual(room_detail(room)["stay"]["group_owes"], owes)

	def test_an_extra_chosen_at_booking_is_owed_before_it_is_on_the_bill(self):  # L45-8
		extra = frappe.get_doc({"doctype": "Experience", "property": PROP, "experience_name": "UT Bike", "price": 50,
		                        "gst_rate": 22}).insert(ignore_permissions=True)
		for collect in ("Hotel", "OTA"):
			with self.subTest(collect=collect):
				x = make_reservation(PROP, self.rt, d(0), d(2), addons=[{
					"experience": extra.name, "description": "UT Bike", "qty": 1, "rate": 50, "amount": 50, "gst_rate": 22}],
					source="OTA", channel="Airbnb", ota_collect=collect, is_pay_at_hotel=1 if collect == "Hotel" else 0).name
				cost = self.cost(x)
				took = cost if collect == "OTA" else 0.0
				def said():
					m = api._stay_balance(x)
					return flt(m["total"]), flt(m["paid"]), flt(m["due"]), api._deposit_state(frappe.get_doc("Reservation", x))["due"]
				before = said()
				self.assertEqual(before[:3], (cost + 61, took, round(cost + 61 - took, 2)))
				flow = checkin.checkin_flow(x)["billing"]
				self.assertEqual((flow["stay_total"], flow["balance_due"]), (cost + 61, round(cost + 61 - took, 2)))
				if collect == "OTA":
					self.assertEqual((before[3], channel_payments.left_to_take_here(frappe.get_doc("Reservation", x))), (61.0, 61.0))
				open_folio(frappe.get_doc("Reservation", x))  # the extra goes on the bill: nothing else is owed
				self.assertEqual(said()[:3], before[:3])
				if collect == "OTA":
					self.assertEqual(said()[3], 61.0)

	def test_the_group_s_page_says_what_its_company_pays(self):  # L45-9
		for rules, credit, want in ((("Laundry",), 1, (False, True, True)), (("Room",), 1, (True, True, False)),
		                            (("Room",), 0, (True, False, False))):
			with self.subTest(rules=rules, credit=credit):
				corp = _corp(f"UT Same Figures {rules[0]} {credit}", credit, rules=rules)
				self.group(company=corp)
				g = api.group_detail(self.g)["group"]
				self.assertEqual((g["company_pays_rooms"], g["company_on_credit"], g["company_pays_extras"]), want)
				for x in frappe.get_all("Reservation", filters={"group_booking": self.g}, pluck="name"):
					api.cancel_reservation(x, "UT")

	def test_what_a_group_s_company_took_on_credit_is_not_paid(self):  # L45-13
		corp = _corp("UT Same Figures Credit", 1, rules=("Room",))
		self.group(company=corp)
		api.add_folio_payment(self.bill, "Cash", 70, kind="Advance")
		for x in frappe.get_all("Reservation", filters={"group_booking": self.g}, pluck="name"):
			post_room_night(frappe.get_doc("Reservation", x), d(0))
		sent = flt(frappe.db.get_value("Folio", self.bill, "balance"))
		api.settle_group_bill(self.g, to_city_ledger=1)

		def said():
			m = api.group_detail(self.g)["money"]
			return m["paid"], m["on_credit"]
		self.assertEqual(said(), (70.0, [{"company": corp, "amount": sent}]))
		account = frappe.db.get_value("City Ledger Account", {"company": corp, "property": PROP})
		ledger.city_ledger_settle(account, 100, "Bank Transfer")  # the company pays part of it
		self.assertEqual(said(), (170.0, [{"company": corp, "amount": round(sent - 100, 2)}]))

	def day(self, n):
		self.at(d(n), *DAY)
		frappe.db.set_value("Property", PROP, "business_date", d(n))
		frappe.clear_document_cache("Property", PROP)

	def told(self, x, house=False):
		"""(paid, still to pay) of a booking, the same on its page, the check-in and Today."""
		money, flow = api.reservation_detail(x)["money"], checkin.checkin_flow(x)["billing"]
		row = next(r for r in api.front_desk_snapshot(PROP)["in_house" if house else "arrivals"] if r["name"] == x)
		page = round(flt(money["paid"]), 2), round(flt(money["due"]), 2)
		self.assertEqual((round(flow["advance_paid"], 2), round(flow["balance_due"], 2)), page)
		self.assertEqual((round(row["paid_total"], 2), round(row["balance_due"], 2)), page)
		self.assertAlmostEqual(flow["stay_total"], money["total"], 2)
		return (*page, flow)

	def test_the_check_in_reads_the_booking_s_own_figure(self):  # HR lote 45, 45g: A2, A3 and the virtual card
		extra = frappe.get_doc({"doctype": "Experience", "property": PROP, "experience_name": "UT Boat", "price": 50,
		                        "gst_rate": 0}).insert(ignore_permissions=True).name
		no_credit, laundry = _corp("UT No Credit", 0, rules=("Room",)), _corp("UT Laundry Only", 1, rules=("Laundry",))
		cases = [(collect, who) for collect in ("OTA", "Virtual card") for who in ("alone", "main room", "company")]
		frappe.db.savepoint("ut_case")
		for collect, who in (*cases, ("", no_credit), ("", laundry)):
			with self.subTest(collect=collect, who=who):
				frappe.db.rollback(save_point="ut_case")  # the two rooms free again
				frappe.local.document_cache = {}
				self.day(0)
				if who in ("main room", "company"):
					kw = {"master_index": 0, "master_pays": "Room only"} if who == "main room" else {"company": no_credit}
					_main, x = self.group(**kw)  # its group's bill is open
				else:
					x = make_reservation(PROP, self.rt, d(0), d(2), company=None if collect else who).name
				res = frappe.get_doc("Reservation", x)
				res.append("addons", {"experience": extra, "description": "UT Boat", "qty": 1, "rate": 50, "amount": 50, "gst_rate": 0})
				if collect:
					res.update({"source": "OTA", "channel": "Airbnb" if collect == "OTA" else "Booking.com", "ota_ref": f"UT{x}",
					            "ota_collect": collect, "is_pay_at_hotel": 0})
				res.save(ignore_permissions=True)
				cost = self.cost(x)
				took, card = cost if collect == "OTA" else 0.0, cost if collect == "Virtual card" else 0.0
				paid, due, flow = self.told(x)
				self.assertEqual((paid, due, flow["card_due"]), (took, round(cost + 50 - took, 2), card))
				self.assertEqual(flow["payer"], "OTA prepaid" if collect else "Company")
				# paid what it says, each part by whom it says: check-out neither asks nor gives back
				if card:
					api.add_folio_payment(open_folio(res), "Card", card, idempotency_key=f"{channel_payments.VIRTUAL_CARD_KEY}ut:{x}")
				api.record_advance(x, round(due - card, 2), "Cash")
				self.assertEqual(self.told(x)[:2], (round(cost + 50, 2), 0.0))
				self.assertEqual(checkin.checkin_flow(x)["billing"]["card_due"], 0.0)
				api.check_in(x, room=self.rooms[1])
				self.assertEqual(self.told(x, house=True)[1], 0.0)
				self.day(2)
				post_remaining_nights(frappe.get_doc("Reservation", x))
				sheet = checkout.checkout_context(x)
				self.assertEqual((sheet["collect"], sheet["refunds"]), ([], []))
				api.check_out(x)

	def test_the_check_in_asks_for_all_a_platform_s_booking_leaves_at_the_hotel(self):  # HR lote 45, 45j: A1
		"""The tax the guest's document added, as the booking's page does: it asked only for the extras."""
		extra = frappe.get_doc({"doctype": "Experience", "property": PROP, "experience_name": "UT Kayak", "price": 50,
		                        "gst_rate": 0}).insert(ignore_permissions=True).name
		addons = [{"experience": extra, "description": "UT Kayak", "qty": 1, "rate": 50, "amount": 50, "gst_rate": 0}]
		for tax, with_extra, asked in ((100, 1, 150.0), (100, 0, 100.0), (0, 0, 0.0)):
			with self.subTest(tax=tax, extra=with_extra):
				x = make_reservation(PROP, self.rt, d(0), d(2), source="OTA", channel="Airbnb", ota_collect="OTA",
				                     ota_ref=f"UT45J{tax}{with_extra}", is_pay_at_hotel=0, addons=addons if with_extra else []).name
				frappe.db.set_value("Reservation", x, "ota_sent", json.dumps({
					"check_in": str(d(0)), "check_out": str(d(2)), "total": self.cost(x) - tax, "currency": "INR"}))
				self.assertEqual(self.told(x)[1], asked)
				step = checkin.checkin_flow(x)["deposit"]
				self.assertEqual((step["advance"]["expected"], step["advance_due"], step["satisfied"], step["advance"]["can_take"]),
				                 (asked, asked, not asked, bool(asked)))
				if asked:  # in two parts: the rest is still asked, and then nothing
					for part, left in ((40, asked - 40), (asked - 40, 0.0)):
						dep = api.record_advance(x, part, "Cash")["deposit"]
						self.assertEqual((dep["due"], self.told(x)[1]), (left, left))
				api.cancel_reservation(x, "UT")
		# one the hotel collects is asked for its advance, as always
		x = make_reservation(PROP, self.rt, d(0), d(2), addons=addons).name
		dep = api._deposit_state(frappe.get_doc("Reservation", x))
		self.assertEqual((dep["pct"], dep["expected"], dep["due"]), (100, self.cost(x), self.cost(x)))

	def test_what_a_company_takes_on_credit_is_told_in_house_and_after_too(self):  # HR lote 45, 45j: A4
		"""Its own company or its group's: the page said 0 / 0 / 0 from the check-in on, and named nobody."""
		from kamra.rooms import room_detail
		pays = _corp("UT Pays The Room", 1, rules=("Room",))
		frappe.db.savepoint("ut_case")
		for who, advance in (("own", 0), ("group", 0), ("group", 70)):
			with self.subTest(who=who, advance=advance):
				frappe.db.rollback(save_point="ut_case")
				frappe.local.document_cache = {}
				self.day(0)
				stays = list(self.group(company=pays)) if who == "group" else [
					make_reservation(PROP, self.rt, d(0), d(2), company=pays).name]
				if advance:
					api.add_folio_payment(self.bill, "Cash", advance, kind="Advance")
				credit = {x: self.cost(x) for x in stays}
				credit[stays[0]] -= advance  # the money that came in pays the first room
				for i, x in enumerate(stays):
					api.check_in(x, room=self.rooms[i])
					api.post_stay_charge(x, "Misc", "UT Minibar", 60)  # 63 with its tax: the guest's own

				def check(x, paid, house=True):
					m = api.reservation_detail(x)["money"]
					self.assertEqual([round(flt(m[k]), 2) for k in ("total", "paid", "covered", "due")],
					                 [round(credit[x] + 63, 2), paid, credit[x], 63.0 - paid])
					self.assertEqual(m["covered_by"], {"company": pays})
					account = api.stay_account(x)
					self.assertEqual([account[k] for k in ("total", "paid", "covered", "due")],
					                 [round(credit[x] + 63, 2), paid, credit[x], 63.0 - paid])
					if house:
						self.told(x, house=True)
						row = next(r for r in api.front_desk_snapshot(PROP)["in_house"] if r["name"] == x)
						room = room_detail(frappe.db.get_value("Reservation", x, "room"))["stay"]
						for shown in (row, room):
							self.assertEqual((shown["covered"], shown["covered_by"]), (credit[x], {"company": pays}))
				for x in stays:
					check(x, 0.0)
					api.add_folio_payment(open_folio(frappe.get_doc("Reservation", x)), "Cash", 63)
					check(x, 63.0)
				self.day(2)
				for x in stays:
					post_remaining_nights(frappe.get_doc("Reservation", x))
					sheet = checkout.checkout_context(x)
					self.assertEqual((sheet["collect"], sheet["refunds"]), ([], []))
					api.check_out(x)
					for y in stays:
						check(y, 63.0, house=False)

	def test_a_fee_put_again_at_another_tax_is_not_still_to_come(self):  # HR lote 45, 45g
		frappe.db.set_value("Property", PROP, "cleaning_fee", 35)
		frappe.clear_document_cache("Property", PROP)
		main, b = self.group(master_index=0, master_pays="Room only")
		for x, room in ((main, self.rooms[0]), (b, self.rooms[1])):
			api.check_in(x, room=room)
		folio = open_folio(frappe.get_doc("Reservation", main))
		fee = frappe.get_doc("Folio", folio).charges[0]
		self.assertEqual(fee.charge_type, "Cleaning Fee")
		before = api._stay_balance(main)["group_owes"]
		void_charge(folio, fee.name, "UT tax of the document")  # as kamra_uy's correct_extra_tax does at the check-in
		api._post_folio_charge(folio, "Cleaning Fee", fee.description, flt(fee.amount), flt(fee.gst_rate) + 10, reservation=main)
		self.assertAlmostEqual(api._stay_balance(main)["group_owes"], before, 2)
		own = api._stay_balance(b)["due"]
		api.add_folio_payment(open_folio(frappe.get_doc("Reservation", b)), "Cash", own)
		self.day(2)
		api.check_out(b)
		due = self.told(main, house=True)[1]
		asked = round(sum(c["amount"] for c in checkout.checkout_context(main)["collect"]), 2)
		self.assertAlmostEqual(due, asked, 2)

	def test_in_house_the_board_owes_what_the_bill_will_charge_beyond_the_total(self):  # HR-504
		rt = make_room_type(PROP, "XTR", base_price=1000, max_extra_beds=1)
		x = make_reservation(PROP, rt, d(0), d(3), room=make_room(PROP, rt, "201"), source="OTA", channel="Booking.com",
		                     ota_ref="UT504", over_capacity_guests=1, over_capacity_charge=30, over_capacity_reason="UT").name
		frappe.db.set_value("Reservation", x, {  # sold by the platform as a whole, without the extra guest
			"auto_price": 0, "amount_before_tax": 0, "tax_amount": 0, "amount_after_tax": 200})
		for n, row in enumerate(frappe.get_all("Reservation Night Rate", filters={"parent": x}, pluck="name", order_by="stay_date")):
			frappe.db.set_value("Reservation Night Rate", row, {"rate": (66.67, 66.67, 66.66)[n], "gst_rate": 0})
		self.assertEqual(api._stay_balance(x)["due"], 290.0)
		api.record_advance(x, 200, "Cash")
		api.check_in(x)
		for exact in (False, True):  # the board's shortcut and the bill, night by night
			m = api._stay_balances([x], exact=exact)[x]
			self.assertEqual((m["total"], m["paid"], m["due"]), (290.0, 200.0, 90.0))

	def on_bills(self, x):
		"""{kind of folio: the kinds of charge on it} of a stay."""
		out = {}
		for kind, charge in frappe.db.sql("""SELECT f.folio_type, fc.charge_type FROM `tabFolio Charge` fc
				JOIN `tabFolio` f ON f.name = fc.parent WHERE f.reservation = %s""", x):
			out.setdefault(kind, set()).add(charge)
		return out

	def test_what_a_platform_was_paid_for_never_goes_to_the_stay_s_company(self):  # HR lote 45, 45h
		"""Out of a group too: the company took the nights on credit and the guest got the platform's money."""
		pays = _corp("UT Pays The Room", 1, rules=("Room", "Laundry", "Late Checkout"))
		frappe.db.savepoint("ut_case")
		for collect, when in (("OTA", "booked"), ("Virtual card", "booked"), ("OTA", "in house"), ("Virtual card", "in house")):
			with self.subTest(collect=collect, when=when):
				frappe.db.rollback(save_point="ut_case")
				frappe.local.document_cache = {}
				self.day(0)
				x = make_reservation(PROP, self.rt, d(0), d(2), company=pays if when == "booked" else None, source="OTA",
				                     channel="Airbnb" if collect == "OTA" else "Booking.com", ota_ref="UT45H",
				                     ota_collect=collect, is_pay_at_hotel=0).name
				cost = self.cost(x)
				api.check_in(x, room=self.rooms[0])
				post_room_night(frappe.get_doc("Reservation", x), d(0))
				if when == "in house":  # the night already billed does not follow the company
					api.change_stay_company(x, "UT the company asked", company=pays)
				res = frappe.get_doc("Reservation", x)
				waits = to_come_by_bill(res)
				self.assertEqual((round(waits["Guest"], 2), waits["Company"]), (round(cost / 2, 2), 0.0))
				# what the hotel charges itself is the company's, as its rules say
				for kind in ("Laundry", "Late Checkout"):
					api.post_stay_charge(x, kind, f"UT {kind}", 100)
				self.assertEqual(self.told(x, house=True)[1], cost if collect == "Virtual card" else 0.0)
				self.day(2)
				post_remaining_nights(res)
				self.assertEqual(self.on_bills(x), {"Guest": {"Room"}, "Company": {"Laundry", "Late Checkout"}})
				if collect == "Virtual card":
					api.add_folio_payment(open_folio(res), "Card", cost, idempotency_key=f"{channel_payments.VIRTUAL_CARD_KEY}ut:{x}")
				sheet = checkout.checkout_context(x)
				self.assertEqual((sheet["collect"], sheet["refunds"]), ([], []))
				api.check_out(x)
		# the hotel's own booking: its company pays the nights, as always
		own = frappe.get_doc("Reservation", make_reservation(PROP, self.rt, d(3), d(4), company=pays).name)
		self.assertEqual(frappe.db.get_value("Folio", target_folio(own, "Room"), "folio_type"), "Company")

	def test_a_platform_s_stay_with_a_company_is_forecast_and_billed_by_the_same_rule(self):  # HR lote 45, 45h
		pays = _corp("UT Pays The Room", 1, rules=("Room", "Laundry", "Late Checkout"))
		ota = {"company": pays, "source": "OTA", "channel": "Airbnb", "ota_collect": "OTA", "is_pay_at_hotel": 0}
		x = make_reservation(PROP, self.rt, d(0), d(2), ota_ref="UT45H1", **ota).name
		# the platform sold it 100 cheaper than it costs here: the tax the guest's document added
		frappe.db.set_value("Reservation", x, "ota_sent", json.dumps({
			"check_in": str(d(0)), "check_out": str(d(2)), "total": self.cost(x) - 100, "currency": "INR"}))
		self.at(d(0), "kamra.books")
		due = api._stay_balance(x)["due"]
		self.assertEqual(due, 100.0)
		rows = [r for day in books.cash_forecast(PROP)["days"] for r in day["items"] if r["reference"] == x]
		self.assertEqual(sum(flt(r["amount"]) for r in rows), due)
		frappe.db.set_value("Reservation", x, "status", "Cancelled")  # its room is free for the group
		# in a group, the same: the nights are the guest's, and the late departure the company's
		main, b = self.group(master_index=0, master_pays="Room only")
		frappe.db.set_value("Reservation", b, {**ota, "ota_ref": "UT45H2"})
		res = frappe.get_doc("Reservation", b)
		kind = {c: frappe.db.get_value("Folio", target_folio(res, c), "folio_type") for c in ("Room", "Late Checkout")}
		self.assertEqual(kind, {"Room": "Guest", "Late Checkout": "Company"})

	def test_the_nights_of_a_platform_s_stay_cut_short_add_up_to_what_it_charges(self):  # HR lote 67, L67-p-2
		"""Three nights sold by a platform for 200 + 10%, cut to two before arrival: 133.34 + 10% is 146.67, and each
		night on its own 73.34. The check-out sheet, its room subtotal and the bill say the nights add up to 146.67."""
		from decimal import ROUND_HALF_UP, Decimal

		def cents(x):  # as a screen writes it
			return float(Decimal(str(x)).quantize(Decimal("0.01"), ROUND_HALF_UP))

		def said(lines):
			return round(sum(cents(ln["amount"] + ln["gst_amount"]) for ln in lines), 2)

		frappe.db.set_value("Property", PROP, "whole_price_follows_dates", 1)
		cases = [(fee, collect, billed) for fee in (0, 40) for collect in ("OTA", "Virtual card") for billed in (0, 1)]
		for n, (fee, collect, billed) in enumerate(cases):
			with self.subTest(cleaning_fee=fee, collect=collect, first_night_billed=billed):
				frappe.db.set_value("Property", PROP, "cleaning_fee", fee)
				frappe.clear_document_cache("Property", PROP)
				x = make_reservation(PROP, self.rt, d(0), d(3), room=make_room(PROP, self.rt, f"3{n:02d}"), source="OTA",
				                     channel="Booking.com", ota_ref=f"UT67P2{n}", ota_collect=collect).name
				frappe.db.set_value("Reservation", x, {
					"auto_price": 0, "amount_before_tax": 200, "tax_amount": 20, "amount_after_tax": 220})
				for k, row in enumerate(frappe.get_all("Reservation Night Rate", filters={"parent": x}, pluck="name",
				                                       order_by="stay_date")):
					frappe.db.set_value("Reservation Night Rate", row, {"rate": (66.67, 66.67, 66.66)[k], "gst_rate": 10})
				api.amend_stay(x, d(0), d(2), confirm_price=1)
				self.assertEqual(self.cost(x), 146.67)  # 133.34 + 10%, rounded once
				api.check_in(x)
				if billed:  # the night audit billed the first night
					post_room_night(frappe.get_doc("Reservation", x), d(0))
				sheet = checkout.checkout_context(x)
				split, room = sheet["bill_split"], sheet["groups"]["Room"]
				self.assertEqual(said(split["will_post_lines"]), split["will_post"])  # «Se carga en el check-out»
				self.assertEqual(said(room["lines"]), room["amount"])  # the room's subtotal
				self.assertEqual(said([ln for ln in room["lines"] if ln["charge_type"] == "Room"]), 146.67)
				self.assertEqual(round(sum(g["amount"] for g in sheet["groups"].values()), 2), split["at_checkout"])
				self.assertEqual(round(split["on_folio_now"] + split["will_post"], 2), split["at_checkout"])
				bill = next(f["folio"] for f in sheet["folios"] if f["side"] == "guest")
				post_remaining_nights(frappe.get_doc("Reservation", x))  # the sheet only previews them
				inv = api.folio_invoice(bill)  # the bill, on the screen and on paper
				self.assertEqual(round(sum(cents(v) for v in inv["shown_totals"].values()), 2),
				                 cents(inv["folio"]["grand_total"]))
				self.assertEqual(round(sum(inv["shown_totals"][c["name"]] for c in inv["folio"]["charges"]
				                           if c["charge_type"] == "Room"), 2), 146.67)
