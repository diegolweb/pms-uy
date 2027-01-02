"""What a season is called is the hotel's own ("Fin de Año", "Enero, 1.ª
quincena"): nothing a guest reads carries it - the searches of the booking page,
of an outside assistant and of the hotel's links, a booking they refuse - in
English, Spanish or Portuguese; the front desk still reads it in the panel.

Runs with `bench run-tests --module kamra.tests.test_season_names_inside`.
"""

from __future__ import annotations

import frappe
from frappe.translate import clear_cache
from frappe.utils import add_days, nowdate

from kamra import api, guest_booking, public_api
from kamra.tests.audit_fixtures import AuditTestCase, make_property, make_room, make_room_type

PROP = "UT Season Names"
NAME = "Quincena Zafiro"  # nowhere else in an answer
SHORT = {
	"en": "These dates need a stay of at least 3 nights.",
	"es": "Para estas fechas, la estadía mínima es de 3 noches.",
	"pt": "Para essas datas, a estadia mínima é de 3 noites.",
}


class TestSeasonNamesInside(AuditTestCase):
	properties = (PROP,)

	def setUp(self):
		super().setUp()
		make_property(PROP, booking_engine_enabled=1, booking_payment_mode="Full online", booking_mode="Instant",
		              minimum_nights=1, maximum_nights=0, cleaning_fee=0, registration_fee=0, deposit_pct=0)
		self.dbl = make_room_type(PROP, "DBL", base_price=90, base_occupancy=2, adults_capacity=2,
		                          children_capacity=0, max_total_occupants=2)
		for n in ("D1", "D2", "D3"):
			make_room(PROP, self.dbl, n)
		self.day = [str(add_days(nowdate(), n)) for n in range(40)]
		self.insert("Season", season_name=NAME, start_date=self.day[3], end_date=self.day[20],
		            adjustment_type="Percent", adjustment_value=10, minimum_nights=3, priority=10,
		            advance_percent=50, is_holiday=1, non_refundable=1)
		self.addCleanup(self.speak, "en")

	def insert(self, doctype: str, **kw):
		return frappe.get_doc({"doctype": doctype, "property": PROP, **kw}).insert(ignore_permissions=True)

	def speak(self, lang: str):
		clear_cache()
		frappe.local.lang = lang

	def unnamed(self, answer):
		self.assertNotIn(NAME.lower(), frappe.as_json(answer).lower())
		return answer

	def test_no_search_names_it(self):
		for lang, short in SHORT.items():
			self.speak(lang)
			for nights in (1, 4):  # below the minimum, and a stay that is sold
				with self.subTest(lang=lang, nights=nights):
					stay = (PROP, self.day[5], self.day[5 + nights])
					(row,) = self.unnamed(public_api.search_stay(*stay, adults=2))
					(kind,) = self.unnamed(public_api.search_rooms(*stay, guests=2))["types"]
					self.unnamed(guest_booking.search(*stay, adults=2))
					if nights == 1:
						self.assertEqual((row["reason"], row["minimum_nights"]), (short, 3))
						self.assertEqual((kind["reason"], kind["minimum_nights"]), (short, 3))
					else:
						self.assertTrue(row["available"] and kind["free"])
					# what the dates ask for is still there
					for rules in (row["quote"]["stay_rules"], kind["stay_rules"]):
						self.assertEqual((rules["minimum_nights"], rules["advance_percent"], rules["is_holiday"],
						                  rules["non_refundable"]), (3, 50, True, True))

	def test_nor_a_search_a_restriction_closes(self):
		self.insert("Rate Restriction", restriction_name="UT " + NAME, start_date=self.day[5], end_date=self.day[5],
		            stop_sell=1)
		stay = (PROP, self.day[5], self.day[9])
		(row,) = self.unnamed(public_api.search_stay(*stay, adults=2))
		(kind,) = self.unnamed(public_api.search_rooms(*stay, guests=2))["types"]
		self.assertTrue(row["reason"] and kind["reason"])
		self.assertTrue(kind["stay_rules"]["non_refundable"])

	def test_nor_a_booking_it_refuses(self):
		web = {"property": PROP, "check_in_date": self.day[5], "check_out_date": self.day[6],
		       "guest_name": "UT Web Guest", "phone": "+59899000303", "email": "web@example.com"}
		for lang, short in SHORT.items():
			self.speak(lang)
			for book in (lambda: public_api.book(room_type=self.dbl, adults=2, **web),
			             lambda: public_api.book_rooms(rooms=[{"room_type": self.dbl, "guests": 2}] * 2, seen_total=198, **web)):
				with self.subTest(lang=lang), self.assertRaises(frappe.ValidationError) as refused:
					book()
				self.assertEqual(self.unnamed(str(refused.exception)), short)

	def test_the_desk_still_reads_it(self):
		self.assertEqual(api.get_quote(PROP, self.dbl, self.day[5], self.day[9])["stay_rules"]["season"], NAME)
		with self.assertRaisesRegex(frappe.ValidationError, f"{NAME} needs a stay of at least 3 nights"):
			api.create_booking(PROP, self.dbl, self.day[5], self.day[6], "UT Desk Guest", phone="+59899000304")
