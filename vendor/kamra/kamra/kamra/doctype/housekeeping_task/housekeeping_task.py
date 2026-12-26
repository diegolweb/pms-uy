# Copyright (c) 2026, HeyKoala and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import add_to_date, get_datetime, now_datetime

# priority -> minutes allowed before the clean is overdue. Defaults - each
# property sets its own in Settings -> Housekeeping (hk_sla_<priority>).
HK_SLA_MINUTES = {"Urgent": 20, "High": 45, "Medium": 90, "Low": 180}


def sla_minutes(property: str | None, priority: str | None) -> int:
	from kamra.settings import get_setting
	p = priority if priority in HK_SLA_MINUTES else "Medium"
	return int(get_setting(property, f"hk_sla_{p.lower()}", HK_SLA_MINUTES[p]))


class HousekeepingTask(Document):
	def before_insert(self):
		if self.task_type == "Inspection" and not self.clean_task and self.room:
			# the clean this inspection checks: its attendant owns the pass
			# rate (kamra.housekeeping.hk_quality)
			self.clean_task = frappe.db.get_value(
				"Housekeeping Task",
				{"room": self.room, "task_type": ("!=", "Inspection"),
				 "status": ("in", ("Done", "Verified"))},
				"name", order_by="modified desc")
		if not self.due_by:
			self.due_by = add_to_date(
				now_datetime(),
				minutes=sla_minutes(self.property, self.priority),
			)

	def validate(self):
		"""What only a supervisor does is refused from a form or the REST API
		too, as api.hk_update_task and api.hk_assign_task refuse it."""
		from kamra.api import _is_room_supervisor
		if self.flags.ignore_permissions or _is_room_supervisor():
			return
		if self.has_value_changed("status") and (
				self.status == "Verified" or (self.task_type == "Inspection" and self.status == "Done")):
			frappe.throw(_("Only a housekeeping supervisor can pass an inspection "
			               "or verify a clean."), frappe.PermissionError)
		if self.has_value_changed("assigned_to_user") and \
				self.assigned_to_user not in (None, "", frappe.session.user):
			frappe.throw(_("Only a housekeeping supervisor can assign tasks."), frappe.PermissionError)

	def on_update(self):
		previous = self.get_doc_before_save()
		old_status = previous.status if previous else None
		if self.status == old_status:
			return
		if self.status in ("Done", "Verified") and not self.completed_on:
			self.db_set("completed_on", now_datetime(), update_modified=False)
		if (self.status == "Verified" and self.task_type == "Inspection"
				and not self.inspection_result):
			self.db_set("inspection_result", "Passed", update_modified=False)
		# Completed cleans flow back into the room's live status so the
		# front desk (and any agent checking availability) sees readiness.
		if self.status in ("Done", "Verified") and (
				self.task_type == "Maintenance" or (self.status == "Done" and self.task_type == "Inspection")):
			# a repair says nothing of the cleaning; an inspection never sets
			# a room back to plain Clean: it is passed by Verified (below), a
			# Done here just closes the task
			if self.due_by and now_datetime() > get_datetime(self.due_by):
				self.db_set("breached", 1, update_modified=False)
		elif self.status == "Done":
			from kamra.housekeeping import notify_room_ready, set_room_cleaning
			# closed because somebody marked the room by hand: it is already so
			by_hand = self.flags.room_is
			in_service = by_hand or set_room_cleaning(self.room, "Clean", self.name)
			if self.due_by and now_datetime() > get_datetime(self.due_by):
				self.db_set("breached", 1, update_modified=False)
			if in_service:
				notify_room_ready(self)
			if by_hand in ("Inspected", "Ready"):
				return  # whoever marked it so passed it
			try:
				from kamra.turnover import on_checkout_clean_done
				on_checkout_clean_done(self)
			except Exception:
				frappe.log_error(title="Turnover inspection spawn failed",
				                 message=frappe.get_traceback(with_context=False))
		elif self.status == "Verified":
			# Inspection verified → Ready (STR) or Inspected (hotel default).
			profile = None
			try:
				from kamra.turnover import get_turnover_profile, mark_room_ready
				profile = get_turnover_profile(self.property)
			except Exception:
				profile = None
			if profile and profile.get("requires_inspection"):
				mark_room_ready(self.room, self.name)
			else:
				from kamra.housekeeping import set_room_cleaning
				set_room_cleaning(self.room, "Inspected", self.name)
