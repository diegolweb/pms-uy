"""Everyone sleeping in the house, one by one (kamra.house_people): the kitchen counts its breakfasts with it, so the
lines are always as many as the people of the stays "In house" lists."""

from __future__ import annotations

import frappe
from frappe.utils import add_to_date, get_datetime, now_datetime

from kamra import api
from kamra.house_people import people_in_house
from kamra.tests.audit_fixtures import (
	PROP_A,
	PROP_B,
	TODAY,
	AuditTestCase,
	d,
	ensure_user,
	make_guest,
	make_property,
	make_reservation,
	make_room,
	make_room_type,
)


class TestHousePeople(AuditTestCase):
	def setUp(self):
		super().setUp()
		make_property(PROP_A)
		self.rt = make_room_type(PROP_A, "HP", adults_capacity=3, children_capacity=2, max_extra_beds=2,
		                         free_child_age=1, child_age_limit=11)

	def stay(self, room, first, register=(), check_in=TODAY, check_out=None, status="Checked In", **fields):
		res = make_reservation(PROP_A, self.rt, check_in, check_out or d(2), room=make_room(PROP_A, self.rt, room),
		                       guest=make_guest(first), **fields)
		for o in register:
			res.append("occupants", o)
		res.status = status
		res.save(ignore_permissions=True)
		return res

	def lines(self, date=None, prop=PROP_A):
		out = people_in_house(prop, date)
		self.assertEqual(len(out["people"]), out["adults"] + out["children"] + out["infants"])
		self.assertEqual({p["reservation"] for p in out["people"]},
		                 {r.name for r in api.front_desk_snapshot(prop, date)["in_house"]})
		return out

	def of(self, res, date=None):
		return [(p["name"], p["kind"], p["age"]) for p in self.lines(date)["people"] if p["reservation"] == res.name]

	def test_a_line_per_person_by_room_the_main_guest_first(self):
		family = self.stay("902", "Zoe", [{"full_name": "Bebo", "age": 1}, {"full_name": "Nina", "age": 8},
		                                  {"full_name": "Abel"}], adults=2, children=2, infants=1)
		pair = self.stay("901", "Yago", adults=2)
		out = self.lines()
		self.assertEqual((out["adults"], out["children"], out["infants"]), (4, 1, 1))
		self.assertEqual([p["room_number"] for p in out["people"]], ["901"] * 2 + ["902"] * 4)
		self.assertEqual(self.of(pair), [(pair.guest_name, "adult", None), (None, "adult", None)])
		self.assertEqual(self.of(family), [(family.guest_name, "adult", None), ("Bebo", "infant", None),
		                                   ("Nina", "child", 8), ("Abel", "adult", None)])
		first = out["people"][2]
		self.assertEqual((first["main"], first["guest_name"], first["check_out_date"], first["room_type_name"]),
		                 (True, family.guest_name, d(2), "UT HP"))
		self.assertFalse({"id_number", "phone", "id_type", "guest"} & set(first))

	def test_who_left_does_not_count_and_nobody_takes_their_place(self):
		res = self.stay("901", "Zoe", [{"full_name": "Gone"}, {"full_name": "Later"}], adults=3)
		gone, later = res.occupants
		frappe.db.set_value("Stay Occupant", gone.name, "left_at", add_to_date(now_datetime(), minutes=-1))
		frappe.db.set_value("Stay Occupant", later.name, "left_at", add_to_date(now_datetime(), days=1))
		self.assertEqual([n for n, *_ in self.of(res)], [res.guest_name, "Later"])

	def test_who_joins_later_counts_from_that_day(self):
		res = self.stay("901", "Zoe", [{"full_name": "Joins"}], adults=2)
		frappe.db.set_value("Stay Occupant", res.occupants[0].name, "arrived_at", get_datetime(f"{d(1)} 15:00:00"))
		self.assertEqual([n for n, *_ in self.of(res)], [res.guest_name])
		self.assertEqual([n for n, *_ in self.of(res, d(1))], [res.guest_name, "Joins"])

	def test_more_names_than_people_booked_are_all_there(self):
		res = self.stay("901", "Zoe", [{"full_name": "One"}, {"full_name": "Two"}], adults=1)
		self.assertEqual(len(self.of(res)), 3)
		# the main guest written again on the register is not one more
		again = self.stay("902", "Yago", [{"full_name": "One"}], adults=2)
		again.append("occupants", {"full_name": again.guest_name})
		again.save(ignore_permissions=True)
		self.assertEqual([n for n, *_ in self.of(again)], [again.guest_name, "One"])

	def test_guests_by_arrangement_count_once(self):
		on_top = self.stay("901", "Zoe", adults=3, over_capacity_guests=1, over_capacity_reason="Agreed")
		inside = self.stay("902", "Yago", adults=4, over_capacity_guests=1, over_capacity_reason="Agreed")
		self.assertEqual((len(self.of(on_top)), len(self.of(inside))), (4, 4))

	def test_another_day_and_another_hotel(self):
		self.stay("901", "Zoe", adults=2)
		later = self.stay("902", "Yago", adults=1, children=1, check_in=d(4), check_out=d(6), status="Confirmed")
		self.assertEqual(self.of(later, d(5)), [(later.guest_name, "adult", None), (None, "child", None)])
		self.assertEqual(len(self.lines(d(5))["people"]), 2)
		self.assertEqual(self.lines(d(6))["people"], [])
		make_property(PROP_B)
		self.assertEqual(self.lines(prop=PROP_B)["people"], [])
		with self.assertRaises(frappe.exceptions.FrappeTypeError):  # a filter is not a hotel
			people_in_house(property=["!=", "x"])

	def test_one_search_finds_a_stay_by_all_the_desk_has_in_hand(self):
		"""The number of a guest in house, the platform's, who comes with them, a phone written another way (the founder,
		31-12). In House and Reservations ask `search`; the search on top and the assistant, find_reservations."""
		from kamra.reservation_search import search
		res = self.stay("907", "Luíz Muñoz", [{"full_name": "Iara Companheira"}], channel="Booking.com",
		                ota_ref="5473925505")
		frappe.db.set_value("Guest", res.guest, {"phone": "+59899123456", "email": "lm.ferro@example.com",
		                                         "id_number": "4.123.456-7"})
		other = self.stay("908", "Zoe", status="Confirmed", check_in=TODAY)
		frappe.db.set_value("Property", PROP_A, "country", "Uruguay")
		number = res.name.rsplit("-", 1)[-1]
		contact = ("099 123 456", "+598 99 123 456", "lm.ferro@example", "41234567")
		seen = (res.name, number, str(int(number)), "5473925505", "5473.925.505", "luiz munoz", "iara", "MUÑOZ 907")
		for text in seen + contact:
			self.assertEqual(search(PROP_A, text)[:1], [res.name], text)
			self.assertEqual([r.name for r in api.find_reservations(PROP_A, text)][:1], [res.name], text)
		self.assertEqual(search(PROP_A, "luiz 908"), [])  # every word, wherever each one is
		self.assertEqual(search(PROP_A, "%"), [])
		self.assertEqual(search(PROP_A, "booking", status="Confirmed"), [])
		self.assertEqual(search(PROP_A, "luiz", among=[other.name]), [])
		self.assertEqual(search(PROP_A, "luiz", among=[other.name, res.name]), [res.name])
		make_property(PROP_B)
		self.assertEqual([search(PROP_B, text) for text in seen + contact], [[]] * 12)
		# who may see the stays and not the guests' details does not find them out by searching
		self.addCleanup(frappe.set_user, "Administrator")
		frappe.set_user(ensure_user("ut-search-revenue@example.com", ["Revenue Manager"]))  # nosemgrep: frappe-setuser
		self.assertEqual(search(PROP_A, "iara"), [res.name])
		self.assertEqual([search(PROP_A, text) for text in contact], [[]] * 4)
		frappe.set_user(ensure_user("ut-search-night@example.com", ["Night Auditor"]))  # nosemgrep: frappe-setuser
		self.assertEqual([search(PROP_A, text) for text in ("luiz munoz", *contact)], [[res.name], [], [], [], []])
		frappe.set_user(ensure_user("ut-search-maid@example.com", ["Housekeeping"]))  # nosemgrep: frappe-setuser
		with self.assertRaises(frappe.PermissionError):
			search(PROP_A, "iara")
