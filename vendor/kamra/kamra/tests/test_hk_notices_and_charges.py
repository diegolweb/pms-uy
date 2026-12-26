"""Late cleans that fall due together are told in one notice, and an account that only
cleans cannot charge the guest (72B)."""

from __future__ import annotations

from unittest.mock import patch

import frappe
from frappe.utils import add_to_date, now_datetime

from kamra import api
from kamra.housekeeping import escalate_overdue_tasks
from kamra.tests.audit_fixtures import PROP_A, AuditTestCase, ensure_user, make_property, make_room, make_room_type


class HousekeepingNoticesAndChargesTestCase(AuditTestCase):
	def setUp(self):
		super().setUp()
		make_property(PROP_A)
		self.rt = make_room_type(PROP_A, "STD")
		frappe.db.set_value("Housekeeping Task", {"property": PROP_A}, "status", "Done")
		self.due = add_to_date(now_datetime(), minutes=-5)
		self.notify = self._stack.enter_context(patch("kamra.housekeeping._notify_role"))

	def late(self, number: str, task_type: str = "Stayover Clean") -> str:
		task = frappe.get_doc({
			"doctype": "Housekeeping Task", "property": PROP_A, "room": make_room(PROP_A, self.rt, number),
			"task_type": task_type, "priority": "Medium", "status": "Pending"}).insert(ignore_permissions=True)
		frappe.db.set_value("Housekeeping Task", task.name, "due_by", self.due)
		return task.name

	def told(self) -> list[tuple[str, str]]:
		return [c.args[1:] for c in self.notify.call_args_list if c.args[0] == PROP_A]

	def bells(self) -> list[str]:
		return frappe.get_all("Kamra Notification", pluck="subject", filters={
			"property": PROP_A, "subject": ("like", "%rooms still to clean%")})

	def test_cleans_due_together_are_one_notice(self):
		tasks = [self.late(n) for n in ("104", "101", "102")]
		self.late("103", "Maintenance")
		escalate_overdue_tasks()
		body = "3 rooms still to clean: 101, 102, 104"
		told = self.told()
		self.assertEqual(len(told), 2, told)
		self.assertIn(("Front Desk", body), told)
		self.assertEqual(sum("Maintenance in room 103" in b for _role, b in told), 1, told)
		self.assertEqual(self.bells(), [body])
		for t in tasks:
			self.assertEqual(frappe.db.get_value("Housekeeping Task", t, ["escalation_level", "breached"]), (1, 1))
		escalate_overdue_tasks()
		self.assertEqual(len(self.told()), 2)

	def test_a_single_late_clean_is_told_as_before(self):
		self.late("101")
		escalate_overdue_tasks()
		[(role, body)] = self.told()
		self.assertEqual(role, "Front Desk")
		self.assertIn("in room 101 is 5 min past due", body)
		self.assertEqual(self.bells(), [])

	def test_only_who_may_bill_posts_minibar(self):
		room = make_room(PROP_A, self.rt, "101")
		frappe.set_user(ensure_user("hk.minibar@test.local", ["Housekeeping"]))  # nosemgrep: frappe-setuser -- the role under test
		self.assertRaises(frappe.PermissionError, api.hk_post_consumable, room, "Minibar", "Water", 50)
		frappe.set_user(ensure_user("fd.minibar@test.local", ["Front Desk"]))  # nosemgrep: frappe-setuser -- the role under test
		with self.assertRaisesRegex(frappe.ValidationError, "No checked-in guest"):  # past the permission
			api.hk_post_consumable(room, "Minibar", "Water", 50)
