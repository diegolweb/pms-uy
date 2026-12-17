# Copyright (c) 2026, HeyKoala and contributors
# For license information, please see license.txt

"""Two requests saved at the same moment: the one the database drops is made again, once, and only when nothing of it
left the house (kamra.lost_race). Against the real database, with a second connection, and no test records: a lost
transaction takes them with it (see test_savings_lost_transaction)."""

from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from kamra import api, ledger
from kamra.lost_race import no_way_back, retry_lost_race
from kamra.savings import log_action
from kamra.tests.test_savings_lost_transaction import _second_connection

ROW = "HR502RACE-"
BUMP = ("INSERT INTO `tabSeries` (`name`, `current`) VALUES (%s, 0) "
        "ON DUPLICATE KEY UPDATE `current` = `current` + 1")


class TestLostRace(IntegrationTestCase):
	def test_the_lost_one_is_made_again_once_and_never_after_asking_outside(self):
		other = _second_connection()
		self.addCleanup(other.close)
		self.addCleanup(frappe.db.rollback)
		self.addCleanup(setattr, frappe.local, "form_dict", frappe.local.form_dict)
		had = getattr(frappe.local, "request", None)
		self.addCleanup(setattr, frappe.local, "request", had)
		frappe.local.request = frappe._dict(path="/api/method/kamra.api.take_money")
		frappe.local.form_dict = frappe._dict(cmd="kamra.api.take_money")
		other.sql(BUMP, (ROW,))
		other.commit()
		runs = []

		@retry_lost_race
		def take_money(outside=False):
			runs.append(1)
			frappe.db.sql("SELECT `current` FROM `tabSeries` WHERE `name` = %s", (ROW,))  # the snapshot
			frappe.db.sql("INSERT INTO `tabSeries` (`name`, `current`) VALUES (%s, 1)", (witness,))
			if outside:
				no_way_back()
			if len(runs) == 1:  # another request is saved meanwhile
				other.sql(BUMP, (ROW,))
				other.commit()
			frappe.db.sql("SELECT `current` FROM `tabSeries` WHERE `name` = %s FOR UPDATE", (ROW,))

		def written():
			return frappe.db.sql("SELECT COUNT(*) FROM `tabSeries` WHERE `name` = %s", (witness,))[0][0]

		frappe.db.rollback()
		witness = f"{ROW}{frappe.generate_hash(length=8)}"
		take_money()
		self.assertEqual((len(runs), written()), (2, 1))
		frappe.db.rollback()

		runs.clear()
		with self.assertRaises(frappe.QueryDeadlockError):
			take_money(outside=True)
		self.assertEqual((len(runs), written()), (1, 0))
		frappe.db.rollback()

		# inside another operation, that one answers for what it had written
		runs.clear()
		frappe.local.form_dict = frappe._dict(cmd="kamra.api.settle_everything")
		with self.assertRaises(frappe.QueryDeadlockError):
			take_money()
		self.assertEqual(len(runs), 1)
		frappe.db.rollback()

		# and the activity log takes its names from no counter that two requests share
		counters = "SELECT `name`, `current` FROM `tabSeries`"
		before = frappe.db.sql(counters)
		log_action("hr502_probe", channel="API")
		self.assertEqual(frappe.db.sql(counters), before)

	def test_a_check_out_that_loses_starts_over_and_a_group_never_tells_a_lost_one_as_done(self):
		other = _second_connection()
		self.addCleanup(other.close)
		self.addCleanup(frappe.db.rollback)
		self.addCleanup(setattr, frappe.local, "form_dict", frappe.local.form_dict)
		self.addCleanup(setattr, frappe.local, "request", getattr(frappe.local, "request", None))
		other.sql(BUMP, (ROW,))
		other.commit()
		runs = []

		def loses_the_first_time(lose_on):
			runs.append(1)
			frappe.db.sql("SELECT `current` FROM `tabSeries` WHERE `name` = %s", (ROW,))  # the snapshot
			if len(runs) == lose_on:  # another request is saved meanwhile
				other.sql(BUMP, (ROW,))
				other.commit()
			if len(runs) >= lose_on:
				frappe.db.sql("SELECT `current` FROM `tabSeries` WHERE `name` = %s FOR UPDATE", (ROW,))

		def asks_for(cmd):
			frappe.db.rollback()
			runs.clear()
			frappe.local.request = frappe._dict(path=f"/api/method/{cmd}")
			frappe.local.form_dict = frappe._dict(cmd=cmd)

		class Reached(Exception):
			pass

		def bills(doc):
			loses_the_first_time(1)
			raise Reached  # the second go got past the point where the first one was lost

		asks_for("kamra.api.check_out")
		stay = frappe._dict(name="HR502-STAY", doctype="Reservation")
		with patch.object(frappe, "get_doc", return_value=stay), \
				patch("kamra.checkout.early_departure_plan", return_value=None), \
				patch("kamra.checkout.assert_no_open_bills", side_effect=bills), \
				self.assertRaises(Reached):
			api.check_out("HR502-STAY")
		self.assertEqual(len(runs), 2)

		# the second room loses: the first one went with it, so both are done again
		def one_room(reservation, pin=None):
			loses_the_first_time(2)
			return {"ok": True}

		asks_for("kamra.ledger.group_checkout")
		with patch.object(frappe, "get_all", return_value=["HR502-A", "HR502-B"]), \
				patch.object(ledger, "quick_checkout", side_effect=one_room):
			out = ledger.group_checkout("HR502-GROUP")
		self.assertEqual(len(runs), 4)
		self.assertEqual([r.get("error") for r in out["results"]], [None, None])

	def test_a_check_out_waits_its_turn_before_it_reads_and_a_booking_cannot_get_in_between(self):
		"""Bookings saved one after the other while a check-out works, as at a busy desk: it held the stay and asked for
		the property last, after the booking had moved the counter it names its cleaning with, and lost its three goes."""
		other = _second_connection()
		self.addCleanup(other.close)
		self.addCleanup(frappe.db.rollback)
		self.addCleanup(setattr, frappe.local, "form_dict", frappe.local.form_dict)
		self.addCleanup(setattr, frappe.local, "request", getattr(frappe.local, "request", None))
		place, name = f"HR517-{frappe.generate_hash(length=8)}", "HR517-STAY"

		def clean():
			frappe.db.rollback()
			other.rollback()
			other.sql("DELETE FROM `tabReservation` WHERE `property` = %s", place)
			other.sql("DELETE FROM `tabProperty` WHERE `name` = %s", place)
			other.commit()

		self.addCleanup(clean)
		other.sql("INSERT INTO `tabProperty` (`name`) VALUES (%s)", place)
		other.sql("INSERT INTO `tabReservation` (`name`, `property`) VALUES (%s, %s)", (name, place))
		other.sql(BUMP, (ROW,))
		other.commit()
		goes = []

		class Reached(Exception):
			pass

		def bills(doc):
			goes.append(1)
			frappe.db.sql("SELECT `current` FROM `tabSeries` WHERE `name` = %s", (ROW,))  # what it reads
			try:  # a booking: the property first, then its number
				other.sql("SELECT `name` FROM `tabProperty` WHERE `name` = %s FOR UPDATE NOWAIT", place)
				other.sql(BUMP, (ROW,))
				other.commit()
			except Exception:
				other.rollback()  # it waits for the check-out
			frappe.db.sql("SELECT `current` FROM `tabSeries` WHERE `name` = %s FOR UPDATE", (ROW,))
			raise Reached

		frappe.db.rollback()
		frappe.db.get_value("Property", place, "name")  # who asks was read before: an old snapshot
		frappe.local.request = frappe._dict(path="/api/method/kamra.api.check_out")
		frappe.local.form_dict = frappe._dict(cmd="kamra.api.check_out")
		with patch.object(frappe, "get_doc", return_value=frappe._dict(name=name, doctype="Reservation")), \
				patch("kamra.checkout.early_departure_plan", return_value=None), \
				patch("kamra.checkout.assert_no_open_bills", side_effect=bills), \
				self.assertRaises(Reached):
			api.check_out(name)
		self.assertEqual(len(goes), 1)

	def test_a_new_group_waits_its_turn_first_and_one_that_always_loses_says_so(self):
		"""Behind bookings made without a pause a group lost its three goes (the counter it named itself with had moved
		since it read) and the desk got a 500."""
		from kamra.kamra.doctype.reservation import reservation
		self.addCleanup(frappe.db.rollback)
		self.addCleanup(setattr, frappe.local, "form_dict", frappe.local.form_dict)
		self.addCleanup(setattr, frappe.local, "request", getattr(frappe.local, "request", None))
		stay = {"property": "HR502-PROP", "group_name": "HR514", "check_in_date": "2031-01-01",
		        "check_out_date": "2031-01-02", "master_pays": "nothing it knows"}  # refused as soon as it is read
		for cmd, its in (("create_group_booking", {"rooms": [], "guest_name": "HR514"}),
		                 ("create_group_with_rooming_list", {"blocks": []})):
			with self.subTest(cmd):
				frappe.db.rollback()
				frappe.local.request = frappe._dict(path=f"/api/method/kamra.api.{cmd}")
				frappe.local.form_dict = frappe._dict(cmd=f"kamra.api.{cmd}")
				with patch.object(reservation, "lock_property_for_inventory",
				                  side_effect=frappe.QueryDeadlockError("1020")) as turn, \
						self.assertRaisesRegex(frappe.ValidationError, "Nothing was booked"):
					getattr(api, cmd)(**stay, **its)
				self.assertEqual(turn.call_count, 3)
				frappe.clear_messages()

	def test_a_new_group_that_loses_at_its_second_room_starts_over_whole(self):
		"""The group and its first room went with the second one: answering with the rooms that came after left a
		booking pointing at a group that does not exist."""
		other = _second_connection()
		self.addCleanup(other.close)
		self.addCleanup(frappe.db.rollback)
		self.addCleanup(setattr, frappe.local, "form_dict", frappe.local.form_dict)
		self.addCleanup(setattr, frappe.local, "request", getattr(frappe.local, "request", None))
		other.sql(BUMP, (ROW,))
		other.commit()
		runs = []

		def one_room(**booking):
			runs.append(booking["group_booking"])
			frappe.db.sql("SELECT `current` FROM `tabSeries` WHERE `name` = %s", (ROW,))  # the snapshot
			if len(runs) == 2:  # another request is saved meanwhile
				other.sql(BUMP, (ROW,))
				other.commit()
				frappe.db.sql("SELECT `current` FROM `tabSeries` WHERE `name` = %s FOR UPDATE", (ROW,))
			return {"reservation": f"HR502-{len(runs)}"}

		rows = [{"room_type": "HR502-TYPE", "guest_name": f"HR502 {n}"} for n in (1, 2)]
		stay = {"property": "HR502-PROP", "group_name": "HR502", "check_in_date": "2031-01-01",
		        "check_out_date": "2031-01-02"}
		for cmd, its in (("create_group_booking", {"rooms": rows, "guest_name": "HR502 1"}),
		                 ("create_group_with_rooming_list", {
		                     "blocks": [{"room_type": "HR502-TYPE", "rooms_blocked": 2}], "guests": rows})):
			with self.subTest(cmd):
				frappe.db.rollback()
				runs.clear()
				frappe.local.request = frappe._dict(path=f"/api/method/kamra.api.{cmd}")
				frappe.local.form_dict = frappe._dict(cmd=f"kamra.api.{cmd}")
				groups = []

				def new_group(values, *name, groups=groups):
					if name:  # the property, not a new record
						return frappe._dict(name=name[0])
					groups.append(frappe._dict(name=f"HR502-GROUP-{len(groups) + 1}", status="Confirmed"))
					groups[-1].insert = lambda ignore_permissions, made=groups[-1]: made
					return groups[-1]

				with patch.object(frappe, "get_doc", side_effect=new_group), \
						patch.object(frappe, "get_cached_value", return_value=None), \
						patch.object(api, "create_booking", side_effect=one_room), \
						patch.object(api, "_guest_for_row", return_value="HR502-GUEST"), \
						patch("kamra.booking_refs.resolve_room_type", side_effect=lambda property, rt: rt), \
						patch("kamra.siu.availability.free_to_sell", return_value=9), \
						patch("kamra.savings.log_action"):
					out = getattr(api, cmd)(**stay, **its)
				self.assertEqual(runs, ["HR502-GROUP-1"] * 2 + ["HR502-GROUP-2"] * 2)
				self.assertEqual((out["group_booking"], out["created"], out["skipped"]),
				                 ("HR502-GROUP-2", ["HR502-3", "HR502-4"], []))
