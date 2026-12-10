"""A child who needs a bed is one more person, whatever the age; an infant who
does not is neither in the price nor in the capacity (Room Type.free_child_age).
The same family costs the same from the booking page that only counts people,
from the desk, from an agent that sends the ages, and on the saved booking. Once
sold, an age written on the register never re-prices the stay.

Runs with `bench run-tests --module kamra.tests.test_children_and_infants`.
"""

from __future__ import annotations

import frappe

from kamra import folio, public_api
from kamra.api import create_booking, update_occupants
from kamra.patches.v48.keep_infants_already_sold import execute as keep_infants
from kamra.tests.audit_fixtures import (
	AuditTestCase,
	d,
	make_property,
	make_reservation,
	make_room,
	make_room_type,
)

PROP = "UT Children Infants"
CI, CO = d(5), d(8)


class TestChildrenAndInfants(AuditTestCase):
	properties = (PROP,)

	def setUp(self):
		super().setUp()
		frappe.local.lang = "en"
		make_property(PROP, booking_engine_enabled=1, booking_payment_mode="Pay at hotel",
		              booking_mode="Instant", minimum_nights=1, maximum_nights=0, cleaning_fee=0)
		# sold by the room; the triple also as a double
		self.double = self._type("DBL", 160, beds=2, extra=0)
		self.triple = self._type("TPL", 160, beds=3, extra=30)
		self.flat = self._type("APT", 290, beds=5, extra=0)

	def _type(self, code, price, beds, extra):
		rt = make_room_type(PROP, code, base_price=price, adults_capacity=beds,
		                    children_capacity=beds - 1, max_total_occupants=beds,
		                    base_occupancy=2 if extra else beds, extra_adult_price=extra,
		                    child_price=extra, children_within_base_occupancy=1,
		                    free_child_age=1, child_age_limit=11)
		for n in range(10):
			make_room(PROP, rt, f"{code}{n}")
		return rt

	def _search(self, adults, ages=None):
		rows = public_api.search_stay(PROP, CI, CO, adults, len(ages or []), child_ages=ages)
		return {r["room_type"]: r["quote"]["amount_after_tax"] for r in rows if r["available"]}

	def test_the_same_family_costs_the_same_everywhere(self):
		for n, (ages, people) in enumerate([([0], 2), ([3], 3), ([1, 3], 3), ([3, 8], 4), ([13], 3)]):
			with self.subTest(ages=ages):
				counted = self._search(people)  # a page that asks only how many
				self.assertEqual(self._search(2, ages), counted)
				self.assertEqual(self.double in counted, people == 2)
				self.assertEqual(self.triple in counted, people <= 3)
				rt = self.triple if people <= 3 else self.flat
				who = {"guest_name": f"UT Family {n}", "phone": f"91980004570{n}"}
				sold = public_api.book(property=PROP, room_type=rt, check_in_date=CI,
				                       check_out_date=CO, email=f"family{n}@example.com",
				                       adults=2, children=len(ages), child_ages=ages, **who)
				desk = create_booking(property=PROP, room_type=rt, check_in_date=CI,
				                      check_out_date=CO, adults=2, children=people - 2,
				                      **{**who, "phone": f"91980004571{n}"})
				for name in (sold["reservation"], desk["reservation"]):
					res = frappe.get_doc("Reservation", name)
					self.assertAlmostEqual(res.amount_after_tax, counted[rt], places=2)
					res.save()
					self.assertAlmostEqual(res.amount_after_tax, counted[rt], places=2)
				self.assertEqual(frappe.db.get_value(
					"Reservation", sold["reservation"], "children"), len([a for a in ages if a < 12]))

	def test_the_ages_of_a_new_booking_say_who_is_an_infant(self):
		with_baby = make_reservation(PROP, self.double, CI, CO, children=1,
		                             occupants=[{"full_name": "UT Partner"},
		                                        {"full_name": "UT Baby", "age": 0}])
		self.assertEqual((with_baby.infants, with_baby.billable_children()), (1, 0))

	def test_an_age_on_the_register_never_reprices_a_sold_stay(self):
		for ages in ([4], [1]):
			res = make_reservation(PROP, self.triple, CI, CO, children=1, auto_price=1)
			sold, key = res.amount_after_tax, res.rate_lock_key
			frappe.db.set_value("Room Type", self.triple, "base_price", 200)
			frappe.clear_document_cache("Room Type", self.triple)
			update_occupants(res.name, [{"full_name": "UT Kid", "age": a} for a in ages])
			res = frappe.get_doc("Reservation", res.name)
			self.assertEqual((res.amount_after_tax, res.rate_lock_key), (sold, key))

	def test_a_night_added_to_a_platform_stay_does_not_charge_the_infant(self):
		for age, night in ((1, 160), (3, 190)):
			res = make_reservation(PROP, self.triple, CI, CO, children=1, auto_price=0,
			                       amount_after_tax=400)
			update_occupants(res.name, [{"full_name": "UT Kid", "age": age}])
			res = frappe.get_doc("Reservation", res.name)
			self.assertEqual(folio._plan_free_night_rate(res, CO), night)

	def test_stays_sold_with_a_free_child_keep_their_price_when_the_age_changes(self):
		frappe.db.set_value("Room Type", self.triple, "free_child_age", 5)
		res = make_reservation(PROP, self.triple, CI, CO, children=1, auto_price=1,
		                       occupants=[{"full_name": "UT Kid", "age": 4}])
		sold, key = res.amount_after_tax, res.rate_lock_key
		# as it was saved before the booking kept its infants
		frappe.db.set_value("Reservation", res.name, "infants", 0)
		keep_infants()
		frappe.db.set_value("Room Type", self.triple, {"free_child_age": 1, "base_price": 200})
		frappe.clear_document_cache("Room Type", self.triple)
		res = frappe.get_doc("Reservation", res.name)
		self.assertEqual(res.infants, 1)
		res.save()
		self.assertEqual((res.amount_after_tax, res.rate_lock_key), (sold, key))
