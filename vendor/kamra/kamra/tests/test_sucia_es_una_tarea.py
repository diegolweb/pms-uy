"""71A: a Dirty room is always one clean that housekeeping can take, and a clean one leaves none open.

By the calls the screens make and with the role that makes them: the desk marks, moves and checks out; an account with
the Housekeeping role alone looks at its phone list and at the board, and works.
"""

from __future__ import annotations

from unittest.mock import patch

import frappe
from frappe.utils import add_days, nowdate

from kamra import api
from kamra import folio as folio_mod
from kamra import housekeeping as hk
from kamra.tests import test_folio_leaks as leaks
from kamra.tests.audit_fixtures import (
	PROP_A,
	TODAY,
	AuditTestCase,
	d,
	ensure_user,
	guest_folio,
	make_property,
	make_reservation,
	make_room,
	make_room_type,
)

MAID = "ut.71a.maid@test.local"
DESK = "ut.71a.desk@test.local"
TASK = "Housekeeping Task"


class ADirtyRoomIsOneTaskTestCase(AuditTestCase):
	properties = (PROP_A,)

	def setUp(self):
		super().setUp()
		self.at(TODAY, "kamra.folio", "kamra.business_date", "kamra.ledger")
		make_property(PROP_A, business_date=TODAY)
		self.rt = make_room_type(PROP_A, "STD", base_price=1000)
		self.room, self.other = (make_room(PROP_A, self.rt, n) for n in ("101", "102"))
		ensure_user(MAID, ["Housekeeping"])
		ensure_user(DESK, ["Front Desk"])
		self.told = self._stack.enter_context(patch("kamra.housekeeping._notify_role"))

	def by(self, user, fn, *args, **kwargs):
		frappe.set_user(user)  # nosemgrep: frappe-setuser -- the role under test
		try:
			return fn(*args, **kwargs)
		finally:
			frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- test fixture

	def mark(self, status, by=DESK, room=None):
		return self.by(by, api.set_housekeeping_status, room or self.room, status)

	def seen(self, room=None):
		"""The room's tasks on the housekeeper's phone, by type."""
		return [(t.task_type, t.priority) for t in self.by(MAID, api.hk_queue, PROP_A)["tasks"]
		        if t.room == (room or self.room)]

	def task(self, room=None):
		return next(t for t in self.by(MAID, api.hk_queue, PROP_A)["tasks"] if t.room == (room or self.room))

	def status(self, room=None):
		return frappe.db.get_value("Room", room or self.room, "housekeeping_status")

	def in_house(self):
		res = make_reservation(PROP_A, self.rt, d(-1), d(0), status="Checked In", room=self.room)
		folio_mod.post_remaining_nights(res)
		return res

	def check_out(self, res):
		folio = guest_folio(res.name)
		api.add_folio_payment(folio, "Cash", leaks._balance(folio))
		self.by(DESK, api.check_out, res.name)

	def test_the_desk_marks_it_dirty_and_housekeeping_does_it(self):
		self.mark("Dirty")
		self.assertEqual(self.seen(), [("Checkout Clean", "High")])
		self.mark("Dirty")
		self.assertEqual(len(self.seen()), 1)
		board = self.by(MAID, api.room_board, PROP_A)
		self.assertFalse(board["can_supervise"])
		room = next(r for r in board["rooms"] if r.name == self.room)
		self.assertEqual((room.housekeeping_status, room["task"]["type"]), ("Dirty", "Checkout Clean"))
		task = self.task()
		self.assertTrue(task["claimable"])
		self.by(MAID, api.hk_claim_task, task.name)
		self.assertTrue(self.task()["mine"])
		self.by(MAID, api.hk_update_task, task.name, "In Progress")
		self.by(MAID, api.hk_update_task, task.name, "Done")
		self.assertEqual((self.status(), self.seen()), ("Clean", []))

	def test_marked_clean_by_hand_leaves_none_and_tells_the_desk(self):
		make_reservation(PROP_A, self.rt, nowdate(), add_days(nowdate(), 2), status="Confirmed", room=self.other)
		for status, by in (("Clean", MAID), ("Inspected", DESK)):
			self.mark("Dirty", room=self.other)
			task = self.task(self.other).name
			self.told.reset_mock()
			self.mark(status, by=by, room=self.other)
			self.assertEqual((self.status(self.other), self.seen(self.other)), (status, []))
			self.assertEqual(self.told.call_count, 1, status)
			self.assertEqual(frappe.db.get_value(TASK, task, "status"), "Done")
			self.assertTrue(frappe.db.exists("Kamra Notification", {
				"reference_name": task, "subject": ("like", "%done%")}))

	def test_check_out_undone_and_moved(self):
		res = self.in_house()
		self.mark("Dirty")
		self.assertEqual(self.seen(), [("Stayover Clean", "Medium")])
		self.check_out(res)
		self.assertEqual(self.seen(), [("Checkout Clean", "High")])
		self.assertEqual(frappe.db.get_value(TASK, self.task().name, "reservation"), res.name)
		self.by(DESK, api.reinstate_checkout, res.name, "Checked out by mistake")
		self.assertEqual((self.status(), self.seen()), ("Dirty", [("Stayover Clean", "Medium")]))
		self.by(DESK, api.move_reservation, res.name, self.other)
		self.assertEqual((self.status(), self.seen()), ("Dirty", [("Checkout Clean", "High")]))
		self.assertEqual(self.seen(self.other), [])

	def test_the_room_form_follows_too(self):
		room = frappe.get_doc("Room", self.room)
		room.housekeeping_status = "Dirty"
		self.by(DESK, room.save)
		self.assertEqual(self.seen(), [("Checkout Clean", "High")])

	def test_one_done_closes_the_ones_asked_for_twice(self):
		for _n in range(3):
			frappe.get_doc({**hk.new_clean(self.room)}).insert(ignore_permissions=True)
		repair = frappe.get_doc({**hk.new_clean(self.room), "task_type": "Maintenance"}).insert(ignore_permissions=True)
		self.mark("Dirty")
		self.assertEqual(sorted(t for t, _p in self.seen()), ["Checkout Clean", "Maintenance"])
		# a repair done says nothing of the cleaning
		self.by(MAID, api.hk_update_task, repair.name, "Done")
		self.assertEqual((self.status(), len(self.seen())), ("Dirty", 1))

	def test_what_is_a_supervisors_is_refused(self):
		for status in ("Inspected", "Ready", "Out of Order"):
			with self.assertRaises(frappe.PermissionError):
				self.mark(status, by=MAID)
			room = frappe.get_doc("Room", self.room)
			room.housekeeping_status = status
			with self.assertRaises(frappe.PermissionError):
				self.by(MAID, room.save)
		self.mark("Dirty")
		self.mark("Out of Order")
		with self.assertRaises(frappe.PermissionError):
			self.mark("Clean", by=MAID)
		self.assertEqual(self.status(), "Out of Order")
		doc = frappe.get_doc(TASK, self.task().name)
		doc.assigned_to_user = DESK
		with self.assertRaises(frappe.PermissionError):
			self.by(MAID, doc.save)
		with self.assertRaises(frappe.PermissionError):
			self.by(MAID, hk.room_discrepancies, PROP_A)

	def test_the_desks_own_notes_are_not_a_guest_request(self):
		note = "Booked by Booking.com outside the stay rules: minimum stay of 2 nights"
		# the phone list goes by the real date
		res = make_reservation(PROP_A, self.rt, nowdate(), add_days(nowdate(), 2), status="Confirmed", room=self.room)
		self.mark("Dirty")
		for notes, shown in ((f"Cuna para el bebé\n{note}", "Cuna para el bebé"), (note, None)):
			frappe.db.set_value("Reservation", res.name, "special_requests", notes)
			self.assertEqual(self.task()["special_requests"], shown)

	def test_the_patch_leaves_every_room_so_in_silence(self):
		from kamra.patches.v48 import one_open_clean_per_dirty_room
		frappe.db.set_value("Room", self.room, "housekeeping_status", "Dirty")
		for _n in range(4):
			frappe.get_doc(hk.new_clean(self.other)).insert(ignore_permissions=True)
		bells = frappe.db.count("Kamra Notification", {"property": PROP_A})
		one_open_clean_per_dirty_room.execute()
		self.assertEqual((self.seen(), self.seen(self.other)), ([("Checkout Clean", "High")], []))
		self.assertTrue(self.task().due_by)
		self.assertEqual(frappe.db.count("Kamra Notification", {"property": PROP_A}), bells)
		self.told.assert_not_called()
		name = self.task().name
		one_open_clean_per_dirty_room.execute()
		self.assertEqual(self.task().name, name)
