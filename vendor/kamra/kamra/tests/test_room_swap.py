"""Two guests who have not arrived swap rooms (kamra.room_swap): both or neither, never two bookings in a room, and
each at the price they had, to the cent.

Runs with `bench run-tests --module kamra.tests.test_room_swap`.
"""

from __future__ import annotations

import threading
from html import unescape
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import add_days, flt, nowdate

from kamra import api, room_swap
from kamra.install import AGENT_EMAIL
from kamra.kamra.doctype.reservation.reservation import Reservation
from kamra.tests.audit_fixtures import AuditTestCase, ensure_user, make_property, make_room, make_room_type
from kamra.tests.test_savings_lost_transaction import _second_connection

PROP = "UT Room Swap"
DESK = "ut-room-swap-desk@kamra.local"
ADMIN = "ut-room-swap-admin@kamra.local"
TOLD = ("Email Queue", "WhatsApp Message", "Channel Message Thread")
CHANGED = "changed while you were looking"
FIELDS = ("room", "room_type", "amount_before_tax", "tax_amount", "amount_after_tax", "discount_amount")


def hotel(prop: str) -> tuple[str, str, list[str], list[str]]:
	"""(double, triple, their rooms): three of each, the triple dearer and sleeping one more."""
	make_property(prop, minimum_nights=1, maximum_nights=0, cleaning_fee=0, registration_fee=0, deposit_pct=0)
	dbl = make_room_type(prop, "DBL", base_price=90.37, base_occupancy=2, adults_capacity=2, children_capacity=0,
	                     max_total_occupants=2, tax_percent=10)
	trp = make_room_type(prop, "TRP", base_price=100.11, base_occupancy=2, adults_capacity=3, children_capacity=2,
	                     max_total_occupants=3, extra_adult_price=30, tax_percent=10)
	for rt in (dbl, trp):
		frappe.clear_document_cache("Room Type", rt)
	return dbl, trp, [make_room(prop, dbl, f"D{n}") for n in (1, 2, 3)], [make_room(prop, trp, f"T{n}") for n in (1, 2, 3)]


def saved(name: str) -> dict:
	doc = frappe.get_doc("Reservation", name)
	return {**{f: doc.get(f) for f in FIELDS},
	        "nights": sorted((str(n.stay_date), flt(n.rate, 6), flt(n.gst_rate, 4)) for n in doc.night_rates)}


def whole(name: str) -> dict:
	"""All there is of it but who saved it and when, and who gave the room and when."""
	doc = frappe.get_doc("Reservation", name).as_dict(convert_dates_to_str=True)
	for f in ("modified", "modified_by", "room_assigned_by", "room_assigned_at", "special_requests", "night_rates"):
		doc.pop(f, None)
	return {**doc, **saved(name)}


def cost(name: str) -> dict:
	return {k: v for k, v in saved(name).items() if k not in ("room", "room_type")}


class TestRoomSwap(AuditTestCase):
	properties = (PROP,)

	def setUp(self):
		super().setUp()
		frappe.local.lang = "en"
		self.dbl, self.trp, self.doubles, self.triples = hotel(PROP)
		self.day = [str(add_days(nowdate(), n)) for n in range(40)]
		self.guests = 0

	def book(self, room: str, first: int = 5, last: int = 10, **kw) -> str:
		self.guests += 1
		kw.setdefault("guest_name", f"Guest {self.guests}")
		return api.create_booking(PROP, kw.pop("room_type", None) or frappe.db.get_value("Room", room, "room_type"),
		                          self.day[first], self.day[last], room=room, **kw)["reservation"]

	def swap(self, a: str, b: str) -> dict:
		return room_swap.swap_rooms(a, b, *(frappe.db.get_value("Reservation", n, "room") for n in (a, b)))

	def refused(self, a: str, b: str, *said: str) -> None:
		"""The screen and the save both say why, and neither booking moves."""
		before = saved(a), saved(b)
		shown = " | ".join(room_swap.swap_preview(a, b)["problems"])
		with self.assertRaises(frappe.ValidationError) as e:
			self.swap(a, b)
		for text in said:
			self.assertIn(text, shown)
			self.assertIn(text, unescape(str(e.exception)))
		self.assertEqual((saved(a), saved(b)), before)

	def test_each_takes_the_others_room_at_the_price_they_had(self):
		frappe.get_doc({"doctype": "Discount Voucher", "property": PROP, "voucher_code": "UTSWAP", "discount_type": "Percent",
		                "value": 10, "min_nights": 1, "max_uses": 0}).insert(ignore_permissions=True)
		kinds = {
			"desk": {}, "voucher": {"voucher_code": "UTSWAP"}, "web": {"source": "Website"},
			"by hand": {"night_prices": [{"date": self.day[6], "price": 71.5}]},
		}
		for i, (kind, its) in enumerate(kinds.items()):
			with self.subTest(kind):
				first = 2 + 6 * i
				a = self.book(self.doubles[0], first, first + 5, **{**its, **(
					{"night_prices": [{"date": self.day[first + 1], "price": 71.5}]} if "night_prices" in its else {})})
				b = self.book(self.triples[0], first, first + 5)
				self.exchange(a, b)

	def test_a_platforms_whole_price_stays_too(self):
		a, b = self.book(self.doubles[0]), self.book(self.triples[0])
		for name, total in ((a, 1050), (b, 1250)):
			doc = frappe.get_doc("Reservation", name)
			doc.update({"source": "OTA", "channel": "Booking.com", "ota_ref": name, "ota_collect": "Hotel", "auto_price": 0,
			            "amount_after_tax": total, "amount_before_tax": total, "tax_amount": 0,
			            "ota_room_type": doc.room_type})
			doc.save(ignore_permissions=True)
		self.exchange(a, b)
		notices = room_swap.swap_preview(a, b)["notices"]
		self.assertEqual([n.split(": ")[1].split(". If")[0][-8:] for n in notices], ["1,050.00", "1,250.00"])
		self.assertIn("If it should be different, change it from the booking.", notices[0])
		self.swap(a, b)
		row = {r["reservation"]: r for r in room_swap.swap_candidates(PROP)}[a]
		self.assertEqual((row["room_number"], row["room_type_name"], row["sold_type_name"], row["channel"]),
		                 ("T1", "UT TRP", "UT DBL", "Booking.com"))

	def test_the_notice_says_who_can_change_the_price(self):
		"""One Airbnb collects, or a virtual card pays, cannot be changed from the booking; one the hotel collects can."""
		airbnb, booking = self.book(self.doubles[0]), self.book(self.triples[0])
		here = "If it should be different, change it from the booking."
		there = "{} collects it: if it should be different, charge the difference separately at the hotel."
		for channel, collect, said in (("Airbnb", "OTA", there), ("Airbnb", None, there),
		                               ("Booking.com", "Virtual card", there), ("Booking.com", "Hotel", here)):
			with self.subTest(channel=channel, collect=collect):
				frappe.db.set_value("Reservation", airbnb, {"source": "OTA", "channel": channel, "ota_collect": collect})
				frappe.db.set_value("Reservation", booking, {"source": "OTA", "channel": "Booking.com", "ota_collect": "Hotel"})
				notices = room_swap.swap_preview(airbnb, booking)["notices"]
				self.assertTrue(notices[0].endswith(said.format(channel)), notices[0])
				self.assertTrue(notices[1].endswith(here), notices[1])
				refused = api._stay_total_blocker(frappe.get_doc("Reservation", airbnb))
				self.assertEqual(bool(refused), said is there)

	def exchange(self, a: str, b: str) -> None:
		"""Swapped, saved again with a note, and swapped back: rooms and types change, no price ever does."""
		was, price, start = (saved(a), saved(b)), (cost(a), cost(b)), (whole(a), whole(b))
		for name in (a, b):
			frappe.db.set_value("Guest", frappe.db.get_value("Reservation", name, "guest"), "email", f"{name.lower()}@example.com")
		told = [frappe.db.count(dt) for dt in TOLD]
		shown = room_swap.swap_preview(a, b)
		self.assertEqual((shown["problems"], len(shown["notices"])), ([], 2))
		self.assertEqual((saved(a), saved(b)), was)
		with patch.object(frappe, "enqueue") as queued, patch.object(frappe, "sendmail") as mail:
			out = self.swap(a, b)
			frappe.db.before_commit.run()
		# nobody is told: no mail, no message, nor a job that would send one later
		self.assertEqual((mail.call_count, [frappe.db.count(dt) for dt in TOLD]), (0, told))
		self.assertEqual([c.args[0] for c in queued.call_args_list if c.args and "channel" not in str(c.args[0])], [])
		now = saved(a), saved(b)
		self.assertEqual([(n["room"], n["room_type"]) for n in now], [(n["room"], n["room_type"]) for n in reversed(was)])
		self.assertEqual((cost(a), cost(b)), price)
		self.assertEqual((out["a"]["room"], out["b"]["room"]), (now[0]["room"], now[1]["room"]))
		for name in (a, b):
			doc = frappe.get_doc("Reservation", name)
			doc.special_requests = "A note"
			doc.save()
		self.assertEqual((saved(a), saved(b)), now)
		log = frappe.get_all("Agent Action Log", filters={"action_type": "room_move", "reference_name": a}, pluck="rationale")
		self.assertEqual(log, [f"{was[0]['room']} → {was[1]['room']} · {was[0]['room_type']} → {was[1]['room_type']} · "
		                       f"rate: source · swapped with {b}"])
		self.swap(a, b)
		self.assertEqual((whole(a), whole(b)), start)

	def test_what_is_in_the_room_stops_it_and_nobody_moves(self):
		a, b = self.book(self.doubles[0], 5, 10), self.book(self.triples[0], 5, 8)
		third = self.book(self.triples[0], 8, 11, guest_name="Third Guest")
		self.refused(a, b, "Third Guest has it from", "Room T1 is not free")
		api.cancel_reservation(third)
		self.assertEqual(room_swap.swap_preview(a, b)["problems"], [])

		block = frappe.get_doc({"doctype": "Room Block", "property": PROP, "room": self.triples[0], "reason": "Maintenance",
		                        "from_date": self.day[9], "to_date": self.day[10], "block_status": "Active"}).insert()
		self.refused(a, b, "Room T1 is blocked from")
		block.db_set("block_status", "Released")

		frappe.db.set_value("Room", self.doubles[0], "housekeeping_status", "Out of Order")
		self.refused(a, b, "Room D1 is out of order.")
		frappe.db.set_value("Room", self.doubles[0], "housekeeping_status", "Clean")

		three = self.book(self.triples[1], 5, 10, adults=3, guest_name="Family Three")
		self.refused(a, three, "Room D1 (UT DBL) sleeps 2 and Family Three's booking is for 3.")

		# the doubles of a night that is not shared are sold, two of them to bookings with no room yet
		c = self.book(self.triples[2], 5, 12, guest_name="Long Stay")
		for _n in range(3):
			self.book(None, 10, 12, room_type=self.dbl, assign_room=0)
		self.refused(a, c, "No UT DBL rooms are left on", "Long Stay cannot move to that type.")

	def test_who_cannot_be_swapped(self):
		a, b = self.book(self.doubles[0]), self.book(self.triples[0])
		roomless = self.book(None, room_type=self.dbl, assign_room=0, guest_name="No Room")
		self.assertEqual(room_swap.swap_preview(a, a)["problems"], ["Choose two different bookings."])
		self.refused(a, roomless, "No Room has no room yet.")
		later = self.book(self.doubles[0], 12, 14)
		self.refused(a, later, "Both already have the same room.")
		with self.assertRaisesRegex(frappe.ValidationError, CHANGED):
			room_swap.swap_rooms(a, b, self.doubles[1], self.triples[0])  # the screen showed another room
		frappe.db.set_value("Reservation", b, "status", "Pending Payment")
		self.refused(a, b, CHANGED)
		self.assertEqual({r["reservation"] for r in room_swap.swap_candidates(PROP)}, {a, roomless, later})

	def test_two_guests_with_the_same_name_are_told_apart(self):
		a, b = self.book(self.doubles[0], guest_name="Same Name"), self.book(self.triples[0], guest_name="same name")
		notices = room_swap.swap_preview(a, b)["notices"]
		self.assertIn(f"({a})", notices[0])
		self.assertIn(f"({b})", notices[1])

	def test_no_rule_about_selling_stops_it(self):
		"""A minimum, a maximum, closed dates or a type sold over its rooms, all of after both were booked."""
		a, b = self.book(self.doubles[0]), self.book(self.triples[0])
		price = cost(a), cost(b)
		frappe.get_doc({"doctype": "Season", "property": PROP, "season_name": "UT Later", "start_date": self.day[1],
		                "end_date": self.day[20], "adjustment_type": "Percent", "adjustment_value": 50,
		                "minimum_nights": 9, "priority": 10}).insert(ignore_permissions=True)
		frappe.get_doc({"doctype": "Channel Restriction", "property": PROP, "date_from": self.day[1],
		                "date_to": self.day[20], "stop_sell": 1, "closed_to_arrival": 1, "closed_to_departure": 1,
		                "max_stay": 2}).insert(ignore_permissions=True)
		frappe.get_doc({"doctype": "Rate Restriction", "property": PROP, "restriction_name": "UT Later",
		                "start_date": self.day[1], "end_date": self.day[20], "stop_sell": 1}).insert(ignore_permissions=True)
		make_property(PROP, minimum_nights=8)
		for name in (self.doubles[2], self.triples[2]):  # one room less of each than there are bookings
			frappe.delete_doc("Room", name, force=True)
		for rt in (self.dbl, self.trp):
			for _n in range(2):
				doc = frappe.get_doc({"doctype": "Reservation", "property": PROP, "room_type": rt, "status": "Confirmed",
				                      "guest": frappe.db.get_value("Reservation", a, "guest"), "check_in_date": self.day[5],
				                      "check_out_date": self.day[10], "adults": 2, "source": "OTA"})
				doc.flags.kamra_oversell = True
				doc.insert(ignore_permissions=True)
		self.assertEqual(room_swap.swap_preview(a, b)["problems"], [])
		self.swap(a, b)
		self.assertEqual((saved(a)["room"], saved(b)["room"]), (self.triples[0], self.doubles[0]))
		self.assertEqual((cost(a), cost(b)), price)

	def test_only_the_admin(self):
		a, b = self.book(self.doubles[0]), self.book(self.triples[0])
		ensure_user(DESK, ["Front Desk"])
		ensure_user(ADMIN, ["Hotel Admin"])
		for user in (DESK, AGENT_EMAIL):
			frappe.set_user(user)  # nosemgrep: frappe-setuser -- each with its own role
			for fn, args in ((room_swap.swap_candidates, (PROP,)), (room_swap.swap_preview, (a, b)),
			                 (room_swap.swap_rooms, (a, b, self.doubles[0], self.triples[0]))):
				with self.subTest(user=user, fn=fn.__name__), self.assertRaises(frappe.PermissionError):
					fn(*args)
		frappe.set_user(ADMIN)  # nosemgrep: frappe-setuser -- the hotel's admin, with no other role
		self.assertEqual({r["reservation"] for r in room_swap.swap_candidates(PROP)}, {a, b})
		self.swap(a, b)
		self.assertEqual(saved(a)["room"], self.triples[0])

	def test_channex_hears_of_each_booking_once_and_the_preview_leaves_nothing(self):
		a, b = self.book(self.doubles[0], 5, 10), self.book(self.triples[0], 6, 12)
		conn = frappe.get_doc({"doctype": "Channel Manager Connection", "property": PROP, "provider": "Channex",
			"active": 1, "external_property_id": "prop-ut", "webhook_secret": "ut-secret"}).insert(ignore_permissions=True).name

		def rows() -> dict:
			return {dt: frappe.db.count(dt) for dt in ("Channel ARI Outbox", "Version", "Comment", "Agent Action Log",
			                                           "Kamra Notification", "Email Queue", "Folio", "Error Log")}
		before, queued = rows(), len(frappe.db.after_commit._functions)
		self.assertEqual(room_swap.swap_preview(a, b)["problems"], [])
		self.assertEqual((rows(), len(frappe.db.after_commit._functions)), (before, queued))

		self.swap(a, b)
		out = frappe.get_all("Channel ARI Outbox", filters={"connection": conn}, fields=["date_from", "date_to", "reason"])
		self.assertEqual(sorted((o.reason, str(o.date_from), str(o.date_to)) for o in out), sorted([
			(f"Reservation {a}", self.day[5], self.day[9]), (f"Reservation {b}", self.day[6], self.day[11])]))
		after = rows()
		self.assertEqual({dt: after[dt] - before[dt] for dt in ("Kamra Notification", "Email Queue", "Folio", "Error Log")},
		                 {"Kamra Notification": 0, "Email Queue": 0, "Folio": 0, "Error Log": 0})
		self.assertEqual(after["Comment"] - before["Comment"], 2)


class TestRoomSwapAtOnce(IntegrationTestCase):
	"""Saved for real, and looked at from another connection, as another request would."""

	def setUp(self):
		frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- test fixture
		frappe.local.lang = "en"
		self.prop = f"UT Swap {frappe.generate_hash(length=8)}"
		self.addCleanup(self.clean)
		self.dbl, self.trp, self.doubles, self.triples = hotel(self.prop)
		self.ci, self.co = str(add_days(nowdate(), 5)), str(add_days(nowdate(), 10))
		self.a, self.b = (api.create_booking(self.prop, rt, self.ci, self.co, f"Swap {rt}", room=room)["reservation"]
		                  for rt, room in ((self.dbl, self.doubles[0]), (self.trp, self.triples[0])))
		frappe.db.commit()  # nosemgrep: frappe-manual-commit -- another connection has to see them
		self.addCleanup(setattr, frappe.local, "form_dict", frappe.local.form_dict)
		self.addCleanup(setattr, frappe.local, "request", getattr(frappe.local, "request", None))
		self.other = _second_connection()
		self.addCleanup(self.other.close)

	def clean(self):
		frappe.db.rollback()
		names = frappe.get_all("Reservation", filters={"property": self.prop}, fields=["name", "guest"])
		for r in names:
			for dt, field in (("Reservation Night Rate", "parent"), ("Version", "docname"), ("Comment", "reference_name")):
				frappe.db.delete(dt, {field: r.name})
			frappe.db.delete("Guest", {"name": r.guest})
		for dt in frappe.get_all("DocField", filters={"fieldname": "property", "options": "Property"}, pluck="parent"):
			if frappe.db.table_exists(dt):
				frappe.db.delete(dt, {"property": self.prop})
		frappe.db.delete("Property", {"name": self.prop})
		frappe.db.commit()  # nosemgrep: frappe-manual-commit -- what setUp saved for real

	def rooms(self) -> tuple:
		"""Where both are, as another connection sees it."""
		self.other.rollback()
		rows = dict(self.other.sql("SELECT name, room FROM `tabReservation` WHERE name IN %s", ((self.a, self.b),)))
		types = dict(self.other.sql("SELECT name, room_type FROM `tabReservation` WHERE name IN %s", ((self.a, self.b),)))
		return rows[self.a], types[self.a], rows[self.b], types[self.b]

	def test_the_second_save_fails_and_the_first_goes_back(self):
		before, real = self.rooms(), Reservation.save

		def fails(doc, *args, **kw):
			if doc.name == self.b:
				frappe.throw("The second one cannot be saved")
			return real(doc, *args, **kw)

		with patch.object(Reservation, "save", fails), self.assertRaisesRegex(frappe.ValidationError, "second one"):
			room_swap.swap_rooms(self.a, self.b, self.doubles[0], self.triples[0])
		frappe.db.commit()  # nosemgrep: frappe-manual-commit -- even if whoever called it kept what is left
		self.assertEqual(self.rooms(), before)
		self.assertEqual(self.other.sql("SELECT COUNT(*) FROM `tabAgent Action Log` WHERE `property` = %s AND action_type = "
		                                "'room_move'", self.prop)[0][0], 0)

	def test_two_at_once_one_wins_and_a_booking_in_between_finds_no_room(self):
		before, site, path = self.rooms(), frappe.local.site, frappe.local.sites_path
		said: dict[str, str] = {}

		def request(name: str, cmd: str, args: tuple, kw: dict) -> None:
			frappe.init(site, sites_path=path)
			frappe.connect()
			try:
				frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- another request of the admin's
				frappe.local.lang = "en"
				frappe.local.request = frappe._dict(path=f"/api/method/{cmd}")
				frappe.local.form_dict = frappe._dict(cmd=cmd)
				frappe.get_attr(cmd)(*args, **kw)
				frappe.db.commit()  # nosemgrep: frappe-manual-commit -- a request that ends well
				said[name] = "saved"
			except Exception as e:
				said[name] = f"{type(e).__name__}: {e}"
			finally:
				frappe.db.rollback()
				frappe.destroy()

		cmd = "kamra.room_swap.swap_rooms"
		frappe.local.request = frappe._dict(path=f"/api/method/{cmd}")
		frappe.local.form_dict = frappe._dict(cmd=cmd)
		rooms = (self.a, self.b, self.doubles[0], self.triples[0])
		room_swap.swap_rooms(*rooms)  # made and not yet saved
		threads = [threading.Thread(target=request, args=args) for args in (
			("swap", cmd, rooms, {}),
			("booking", "kamra.api.create_booking",
			 (self.prop, self.dbl, self.ci, self.co, "Late Guest"), {"room": self.doubles[0]}))]
		for t in threads:
			t.start()
		for t in threads:
			t.join(2)
		self.assertEqual((said, self.rooms()), ({}, before))  # both wait, and nobody sees a half
		frappe.db.commit()  # nosemgrep: frappe-manual-commit -- the first request ends
		for t in threads:
			t.join(30)
		self.assertIn(CHANGED, said["swap"])
		self.assertIn("already booked", said["booking"])
		self.assertEqual(self.rooms(), (self.triples[0], self.trp, self.doubles[0], self.dbl))
		in_double = self.other.sql("SELECT name FROM `tabReservation` WHERE property = %s AND room = %s",
		                           (self.prop, self.doubles[0]))
		self.assertEqual([r[0] for r in in_double], [self.b])
