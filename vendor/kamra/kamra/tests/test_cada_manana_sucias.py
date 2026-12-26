"""71F: every morning at 07:00 the rooms whose guest sleeps there tonight too turn Dirty by themselves, each with one
clean that housekeeping can take until 17:00, and one bell for them all."""

from __future__ import annotations

from datetime import datetime
from unittest.mock import patch

import frappe
from frappe.utils import get_system_timezone

from kamra import api
from kamra import folio as folio_mod
from kamra import housekeeping as hk
from kamra.localization import desk_language
from kamra.settings import clear_cache
from kamra.tests.audit_fixtures import PROP_A, TODAY, d, make_reservation, make_room
from kamra.tests.test_credit_control import set_setting
from kamra.tests.test_sucia_es_una_tarea import MAID, TASK, ADirtyRoomIsOneTaskTestCase as Rooms

BELL = "Kamra Notification"
STAYOVER = [("Stayover Clean", "Medium")]


class EveryMorningTestCase(Rooms):
	def setUp(self):
		super().setUp()
		clear_cache(PROP_A)
		self.addCleanup(clear_cache, PROP_A)  # what is switched off here outlives the rollback
		# the hotel's clock is the site's here; one behind it is a case of its own
		frappe.db.set_value("Property", PROP_A, "timezone", get_system_timezone())
		self.clock("07:00")
		self.rooms = {n: make_room(PROP_A, self.rt, n) for n in ("201", "202", "203", "204", "205", "206")}

	def clock(self, at, day=TODAY):
		moment = datetime.fromisoformat(f"{day} {at}:00")
		for name in ("frappe.utils.now_datetime", "kamra.housekeeping.now_datetime"):
			self._stack.enter_context(patch(name, return_value=moment))

	def stay(self, room, since=-1, until=2):
		res = make_reservation(PROP_A, self.rt, d(since), d(until), status="Checked In", room=room)
		res.db_set("actual_check_in", f"{d(since)} 15:00:00")
		return res

	def bells(self):
		return frappe.get_all(BELL, filters={"property": PROP_A}, fields=["subject", "route"], order_by="creation asc",
		                      limit_page_length=0)

	def test_the_rooms_that_stay_and_no_other(self):
		stays, dirty, leaves, came, broken, _free = self.rooms.values()
		for room in (self.room, stays, dirty, broken):
			self.stay(room)
		self.stay(leaves, until=0)
		self.stay(came, since=0)
		# booked for last night, came in at two this morning
		late = self.stay(self.other)
		frappe.db.set_value("Reservation", late.name, "actual_check_in", f"{TODAY} 02:00:00")
		self.mark("Dirty", room=dirty)
		self.mark("Out of Order", by="Administrator", room=broken)
		every = (self.room, self.other, *self.rooms.values())
		before = {r: (self.status(r), self.seen(r)) for r in every}
		bells = len(self.bells())

		hk.dirty_occupied_rooms()
		after = {r: (self.status(r), self.seen(r)) for r in every}
		self.assertEqual(after, {**before, self.room: ("Dirty", STAYOVER), stays: ("Dirty", STAYOVER)})
		self.assertEqual(before[dirty], ("Dirty", STAYOVER))
		task = self.task()
		self.assertEqual((task["claimable"], str(task.due_by)), (True, f"{TODAY} 17:00:00"))
		rung = self.bells()[bells:]
		self.assertEqual([b.route for b in rung], ["/housekeeping-board"])
		said = frappe._("Today's cleaning: {0} occupied rooms", lang=desk_language(PROP_A)).format(2)
		self.assertEqual(rung[0].subject, said)

		hk.dirty_occupied_rooms()
		self.assertEqual({r: (self.status(r), self.seen(r)) for r in every}, after)
		# cleaned at nine: a run made late, or twice, does not ask for it again
		self.by(MAID, api.hk_claim_task, task.name)
		self.by(MAID, api.hk_update_task, task.name, "Done")
		frappe.db.set_value(TASK, task.name, "completed_on", f"{TODAY} 09:00:00")
		bells = len(self.bells())
		self.clock("13:50")
		hk.dirty_occupied_rooms()
		self.assertEqual((self.status(), self.seen(), len(self.bells())), ("Clean", [], bells))
		# the next morning, again
		self.clock("07:00", d(1))
		hk.dirty_occupied_rooms()
		self.assertEqual((self.status(), self.seen()), ("Dirty", STAYOVER))

	def test_the_check_out_leaves_one_clean(self):
		res = self.stay(self.room, until=1)
		hk.dirty_occupied_rooms()
		self.assertEqual(self.seen(), STAYOVER)
		self.at(d(1), "kamra.folio", "kamra.business_date", "kamra.ledger")
		frappe.db.set_value("Property", PROP_A, "business_date", d(1))
		folio_mod.post_remaining_nights(res)
		self.check_out(res)
		self.assertEqual(self.seen(), [("Checkout Clean", "High")])

	def test_off_or_past_two_nothing(self):
		self.stay(self.room)
		self.clock("14:00")
		hk.dirty_occupied_rooms()
		self.assertEqual((self.status(), self.seen()), ("Clean", []))
		self.clock("07:00")
		set_setting(PROP_A, "hk_daily_clean", 0)
		hk.dirty_occupied_rooms()
		self.assertEqual((self.status(), self.seen()), ("Clean", []))

	def test_the_hours_are_the_hotels(self):
		self.stay(self.room)
		frappe.db.set_value("Property", PROP_A, "timezone", "America/Montevideo")
		with patch("frappe.utils.get_system_timezone", return_value="Europe/London"):
			self.clock("17:30")  # 14:30 at the hotel
			hk.dirty_occupied_rooms()
			self.assertEqual(self.seen(), [])
			self.clock("10:00")  # 07:00 at the hotel
			hk.dirty_occupied_rooms()
		self.assertEqual(str(self.task().due_by), f"{TODAY} 20:00:00")

	def test_one_room_failing_leaves_the_rest_marked(self):
		self.stay(self.room)
		self.stay(self.other)
		real = hk.set_room_status
		logged = {"method": ("like", f"Daily cleaning not set: {self.room}%")}
		errors = frappe.db.count("Error Log", logged)  # one is never rolled back

		def fails(room, *args, **kwargs):
			out = real(room, *args, **kwargs)
			if room == self.room:
				raise ValueError("no")
			return out

		with patch.object(hk, "set_room_status", fails):
			hk.dirty_occupied_rooms()
		self.assertEqual((self.status(), self.seen()), ("Clean", []))
		self.assertEqual((self.status(self.other), self.seen(self.other)), ("Dirty", STAYOVER))
		self.assertEqual(frappe.db.count("Error Log", logged), errors + 1)


# only this module's cases: the parent's run in their own
for _name in [n for n in dir(Rooms) if n.startswith("test_")]:
	setattr(EveryMorningTestCase, _name, None)
del Rooms
