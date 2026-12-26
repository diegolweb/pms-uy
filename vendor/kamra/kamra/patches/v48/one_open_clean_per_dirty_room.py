"""71A: a room marked Dirty by hand had no clean to take, and one checked out several times had several. Every Dirty room
is left with one open clean, every room marked clean with no routine one, telling nobody. Safe to rerun."""

import frappe

from kamra.housekeeping import CLEANS, OPEN, ROUTINE_CLEANS, _close_repeats, in_order, new_clean


def execute():
	cleans = {}
	for t in frappe.get_all(
			"Housekeeping Task", filters={"task_type": ("in", CLEANS), "status": ("in", OPEN)},
			fields=["name", "room", "task_type", "status", "assigned_to_user", "creation"], limit_page_length=0):
		cleans.setdefault(t.room, []).append(t)
	extra, born = [], 0
	for room, status in frappe.get_all("Room", fields=["name", "housekeeping_status"], as_list=True, limit_page_length=0):
		have = in_order(cleans.get(room, []))
		if status in ("Dirty", "Out of Order"):
			extra += have[1:]
			if status == "Dirty" and not have:
				_quietly(new_clean(room))
				born += 1
		else:
			extra += [t for t in have if t.task_type in ROUTINE_CLEANS]
	_close_repeats(extra)
	print(f"71A: {born} cleans opened, {len(extra)} repeated cleans closed")


def _quietly(values: dict) -> None:
	"""The row alone: its insert hooks would ring the bell."""
	doc = frappe.get_doc(values)
	doc.before_insert()  # its deadline
	doc.set_user_and_timestamp()
	doc.set_new_name()
	doc.db_insert()
