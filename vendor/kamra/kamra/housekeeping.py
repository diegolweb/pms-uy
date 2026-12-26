"""Housekeeping SLA escalation and completion alerts.

Every open task carries a due_by (set from its priority). This module runs
on a schedule: once a task is past due it escalates - first to the front
desk (the duty desk that is staffed around the clock), then, once it is a
full SLA late, to the property's Hotel Admins - and notifies over the
property's connected WhatsApp channel (falling back to the activity log when
no channel is wired). The cleans that fall due together go in one notice, in
the bell too. Completing a checkout clean for a room with an arrival today
pings the front desk that the room is ready.

And a room's cleaning status with its work: a Dirty room has one open clean,
and only one; a room marked Clean, Inspected or Ready has none left to do.
Whoever writes the status goes through set_room_status (or, when the record
itself was saved, follow_status).

Every morning the rooms whose guest sleeps there tonight too turn Dirty by
themselves (dirty_occupied_rooms), with the rest of the shift to clean them.
"""

from datetime import datetime, time, timedelta

import frappe
from frappe import _
from frappe.utils import add_to_date, get_datetime, now_datetime, time_diff_in_seconds

from kamra.authz import assert_property_access, require_roles
from kamra.kamra.doctype.housekeeping_task.housekeeping_task import sla_minutes
from kamra.lost_race import LOST, asked_property, property_of, retry_lost_race
from kamra.notifications import in_desk_language, record, room_no
from kamra.panel_language import kept_lang

HK_SUPERVISOR = "Housekeeping Supervisor"

# escalation_level -> the role we notify at that level (_overdue_line must
# say who was actually told)
_ESCALATION_ROLE = {1: "Front Desk", 2: "Hotel Admin"}

# the work that leaves a room clean; an Inspection or a Maintenance is not one
CLEANS = ("Checkout Clean", "Stayover Clean", "Deep Clean")
# a Deep Clean is a job of its own: a room marked clean does not say it was done
ROUTINE_CLEANS = CLEANS[:2]
OPEN = ("Pending", "In Progress")

# the daily clean of the occupied rooms (hooks.py starts it at 07:00): late, it still counts up to
# MORNING_ENDS; its tasks are due when the shift ends, not a priority's minutes after 07:00
MORNING_ENDS = time(14)
SHIFT_ENDS = time(17)


def escalate_overdue_tasks():
	"""Scheduled: bump overdue tasks up the escalation ladder and alert."""
	now = now_datetime()
	tasks = frappe.get_all(
		"Housekeeping Task",
		filters={"status": ("in", ["Pending", "In Progress"]),
		         "due_by": ("<", now)},
		fields=["name", "property", "room", "task_type", "priority",
		        "due_by", "escalation_level"],
	)
	late = {}
	for t in tasks:
		overdue_min = time_diff_in_seconds(now, get_datetime(t.due_by)) / 60
		sla = sla_minutes(t.property, t.priority)
		# level 1 the moment it's overdue; level 2 once it's a full SLA late
		target = 2 if overdue_min >= sla else 1
		if target > (t.escalation_level or 0):
			# the cleans that fall due together are told together; any other job, by itself
			late.setdefault((t.property, target, t.task_type in CLEANS or t.name), []).append(t)
	for (_property, level, _job), group in late.items():
		_escalate(group, level, now)


def _escalate(tasks, level, now):
	"""Raise `tasks` (all of one property) to `level` and tell who answers for it: one line for the
	cleans of several rooms, the task's own line for a single one."""
	still = dict(frappe.get_all("Housekeeping Task", filters={
		"name": ("in", [t.name for t in tasks]), "status": ("in", OPEN)}, fields=["name", "due_by"], as_list=True))
	# not the ones done, or asked for again by a check-out, while the ones before were told
	tasks = [t for t in tasks if t.name in still and still[t.name] == t.due_by]
	if not tasks:
		return
	frappe.db.set_value(
		"Housekeeping Task", {"name": ("in", [t.name for t in tasks])},
		{"escalation_level": level, "breached": 1}, update_modified=False)
	# a check-out of those rooms writes on these tasks: it must not wait for as long as the messages take
	frappe.db.commit()  # nosemgrep: frappe-manual-commit -- scheduler job: each notice stands on its own

	property = tasks[0].property
	rooms = sorted({room_no(t.room) for t in tasks}, key=lambda n: (len(n), n))
	bodies = {t.name: in_desk_language(property, lambda t=t: _overdue_line(t, level, now)) for t in tasks}
	if len(rooms) > 1:
		body = in_desk_language(
			property, lambda: _("{0} rooms still to clean: {1}").format(len(rooms), ", ".join(rooms)))
		record(property, "housekeeping", body, route="/housekeeping-board")
		told = [body]
	else:
		told = bodies.values()
	for body in told:
		_notify_role(property, _ESCALATION_ROLE.get(level, "Hotel Admin"), body)
	from kamra.savings import log_action
	for t in tasks:
		log_action("hk_escalation", "Housekeeping Task", t.name, property, rationale=bodies[t.name])


def _overdue_line(task, level, now) -> str:
	text = (_("Housekeeping overdue: {0} in room {1} is {2} min past due - escalated to the front desk.")
	        if level == 1 else
	        _("Housekeeping overdue: {0} in room {1} is {2} min past due - escalated to the hotel admin."))
	overdue_min = time_diff_in_seconds(now, get_datetime(task.due_by)) / 60
	return text.format(_(task.task_type), room_no(task.room), int(overdue_min))


def set_room_cleaning(room: str, status: str, task: str) -> bool:
	"""What a cleaning or inspection task leaves the room as; the room's other
	routine cleans were for the same dirt and end with it. A room Out of
	Order stays so, and off sale: only someone putting it back in service
	(api.set_housekeeping_status) ends that. Returns whether it was set."""
	if frappe.db.get_value("Room", room, "housekeeping_status") == "Out of Order":
		_close_repeats(t for t in open_cleans(room, ROUTINE_CLEANS) if t.name != task)
		return False
	set_room_status(room, status, by_task=task)
	return True


def set_room_status(room: str, status: str, *, occupancy: str | None = None, job: dict | None = None,
                    by_task: str | None = None, quiet: bool = False) -> str | None:
	"""Write a room's cleaning status and leave its work as the status says
	(follow_status). `occupancy`: the guest left or came back with it."""
	# one at a time per room: two people marking it at once make one clean
	frappe.db.get_value("Room", room, "name", for_update=True)
	values = {"housekeeping_status": status}
	if occupancy:
		values["occupancy_status"] = occupancy
	frappe.db.set_value("Room", room, values)
	return follow_status(room, status, job={} if occupancy and job is None else job, by_task=by_task,
	                     quiet=quiet)


def follow_status(room: str, status: str, *, job: dict | None = None, by_task: str | None = None,
                  quiet: bool = False) -> str | None:
	"""A Dirty room has one open clean, and its name is returned: the one it
	had, or a new one for whoever takes it. With `job` (what the room's turn
	asks of it: its stay, whose it is) the one it had becomes that one, with a
	new deadline. Any other status leaves no routine clean open: the one there
	was ends as if done from the phone, unless `by_task`, the task that made
	the room so, already told. Out of Order touches nothing. `quiet`: a new
	clean rings no bell of its own."""
	if status == "Out of Order":
		return None
	if status == "Dirty":
		return _one_open_clean(room, job, quiet)
	left = [t for t in open_cleans(room, ROUTINE_CLEANS) if t.name != by_task]
	if left and not by_task:
		doc = frappe.get_doc("Housekeeping Task", left.pop(0).name)
		doc.status = "Done"
		doc.flags.room_is = status  # what was chosen by hand stays
		doc.save(ignore_permissions=True)
	_close_repeats(left)
	return None


def open_cleans(room: str, types=CLEANS) -> list:
	"""The room's open cleans, the one that stays first."""
	return in_order(frappe.get_all(
		"Housekeeping Task", filters={"room": room, "task_type": ("in", types), "status": ("in", OPEN)},
		fields=["name", "room", "task_type", "status", "assigned_to_user", "creation"], limit_page_length=0))


def in_order(cleans: list) -> list:
	"""Of several cleans of one room: the one being done, then one somebody
	has, then a Deep Clean (it covers the others), then the newest."""
	newest = sorted(cleans, key=lambda t: (str(t.creation), t.name), reverse=True)
	return sorted(newest, key=lambda t: (t.status != "In Progress", not t.assigned_to_user,
	                                     t.task_type != "Deep Clean"))


def _close_repeats(cleans) -> None:
	"""Close the cleans that were asked for twice, telling nobody. Without
	completed_on: nobody did them, so they don't count as anyone's
	(hk_quality)."""
	names = [t.name for t in cleans]
	if names:
		frappe.db.set_value("Housekeeping Task", {"name": ("in", names)}, "status", "Done")


def _one_open_clean(room: str, job: dict | None, quiet: bool = False) -> str:
	cleans = open_cleans(room)
	_close_repeats(cleans[1:])
	if cleans and job is None:
		return cleans[0].name
	values = {**new_clean(room), **(job or {})}
	if not cleans:
		doc = frappe.get_doc(values)
		doc.flags.no_bell = quiet  # notifications.on_housekeeping_task_insert
		return doc.insert(ignore_permissions=True).name
	doc = frappe.get_doc("Housekeeping Task", cleans[0].name)
	values.pop("status")
	if doc.task_type == "Deep Clean" and values["task_type"] == "Checkout Clean":
		values["task_type"] = "Deep Clean"  # a job of its own, still to do; it covers the check-out's
	doc.update({"reservation": None, **values, "escalation_level": 0, "breached": 0,
	            "due_by": add_to_date(now_datetime(), minutes=sla_minutes(values["property"], values["priority"]))})
	doc.save(ignore_permissions=True)
	return doc.name


def new_clean(room: str) -> dict:
	"""The clean a Dirty room asks for now: for the next guest if it is empty,
	for the one in it if not."""
	r = frappe.db.get_value("Room", room, ["property", "occupancy_status"], as_dict=True)
	kind, priority = (("Stayover Clean", "Medium") if r.occupancy_status == "Occupied"
	                  else ("Checkout Clean", "High"))
	return {"doctype": "Housekeeping Task", "property": r.property, "room": room,
	        "task_type": kind, "priority": priority, "status": "Pending"}


def dirty_occupied_rooms():
	"""Scheduled, 07:00 on the site's clock: the rooms whose guest sleeps there
	tonight too turn Dirty, each with its clean. One property failing never
	stops the rest."""
	for p in frappe.get_all("Property", filters={"disabled": 0}, pluck="name"):
		try:
			dirty_occupied_rooms_of(p)
		except Exception:
			frappe.db.rollback()
			_morning_failed(p, p)


def dirty_occupied_rooms_of(property: str, now: datetime | None = None) -> list[str]:
	"""The rooms it turned Dirty. Left as they are: the one whose guest leaves
	today (its clean comes with the check-out) or came in today, whatever night
	the stay is of, the one Out of Order, the one already Dirty, and the one
	cleaned since midnight, so a second run changes nothing."""
	from kamra.no_show import property_now
	now = now or property_now(property)
	if now.time() >= MORNING_ENDS or not _feature_on(property, "hk_daily_clean"):
		return []
	# tasks and check-ins are written on the site's clock (two readings of it: to the minute)
	ahead = timedelta(minutes=round((now_datetime() - now).total_seconds() / 60))
	midnight, due_by = (datetime.combine(now.date(), t) + ahead for t in (time(), SHIFT_ENDS))
	staying = {"property": property, "status": "Checked In",
	           "check_in_date": ("<", str(now.date())), "check_out_date": (">", str(now.date()))}
	done = []
	for stay in frappe.get_all("Reservation", filters=staying, fields=["name", "room", "actual_check_in"],
	                           order_by="room asc", limit_page_length=0):
		if stay.actual_check_in and get_datetime(stay.actual_check_in) >= midnight:
			continue
		# a whole-villa stay holds the rooms of the villa
		rooms = [stay.room] if stay.room else \
			frappe.get_doc("Reservation", stay.name)._occupied_rooms(checking_in=False)
		for room in rooms:
			frappe.db.commit()  # nosemgrep: frappe-manual-commit -- scheduler job: each room stands on its own
			frappe.db.savepoint("morning_clean")
			try:
				if _dirty_this_morning(room, {**staying, "name": stay.name, "room": stay.room or ("is", "not set")},
				                       midnight, due_by):
					done.append(room)
			except Exception as e:
				# this room only; a lost race already took its savepoint with it
				frappe.db.rollback(save_point=None if isinstance(e, LOST) else "morning_clean")
				_morning_failed(property, room)
	if done:
		record(property, "housekeeping", lambda: (
			_("Today's cleaning: 1 occupied room") if len(done) == 1
			else _("Today's cleaning: {0} occupied rooms").format(len(done))), route="/housekeeping-board")
	frappe.db.commit()  # nosemgrep: frappe-manual-commit -- scheduler job: the next property stands on its own
	return done


def _dirty_this_morning(room: str, stay: dict, midnight: datetime, due_by: datetime) -> bool:
	# the room's turn first, then what is true now: its guest may be leaving at this moment
	status = frappe.db.get_value("Room", room, "housekeeping_status", for_update=True)
	if status in ("Dirty", "Out of Order") or not frappe.db.exists("Reservation", stay):
		return False
	if frappe.db.exists("Housekeeping Task", {
			"room": room, "task_type": ("in", CLEANS), "completed_on": (">=", midnight)}):
		return False
	# a Deep Clean somebody asked for stays the one to do
	job = None if open_cleans(room) else {"task_type": "Stayover Clean", "priority": "Medium", "due_by": due_by}
	set_room_status(room, "Dirty", job=job, quiet=True)
	return True


def _morning_failed(property: str, what: str) -> None:
	from kamra.privacy import guest_traceback
	frappe.log_error(title=f"Daily cleaning not set: {what}"[:140], message=guest_traceback(stays=(property, None)))
	frappe.db.commit()  # nosemgrep: frappe-manual-commit -- keeps the error after the rollback before it


def notify_room_ready(task):
	"""Completion alert - only for the time-critical case: a checkout clean
	finished for a room with a guest arriving today."""
	if task.task_type != "Checkout Clean":
		return
	from frappe.utils import nowdate
	arriving = frappe.db.exists(
		"Reservation",
		{"room": task.room, "status": "Confirmed", "check_in_date": nowdate()})
	if not arriving:
		return
	_notify_role(task.property, "Front Desk", in_desk_language(
		task.property, lambda: _("Room {0} is ready for today's arrival.").format(room_no(task.room))))


def _notify_role(property, role, body):
	"""WhatsApp everyone holding `role` at this property (by their User
	mobile number). Staff limited to other properties are left out. Graceful:
	send_outbound logs and no-ops without a connected channel, so this never
	raises into the caller."""
	from kamra.agents_channels import send_outbound
	from kamra.authz import restricted_properties
	users = frappe.get_all(
		"Has Role", filters={"role": role, "parenttype": "User"}, pluck="parent")
	if not users:
		return
	phones = frappe.get_all(
		"User", filters={"name": ("in", users), "enabled": 1},
		fields=["name", "mobile_no"])
	for p in phones:
		allowed = restricted_properties(p.name)  # None: not limited to any
		if p.mobile_no and (allowed is None or property in allowed):
			try:
				send_outbound(property, "WhatsApp", p.mobile_no, body)
			except Exception:
				pass  # notify every recipient independently; one failure must not stop the rest


# ── #560: room status cases, inspection pass rate and turn time ─────────────
# Both sit in the Housekeeping module and behind its settings
# (hk_discrepancy_cases, hk_quality_report): off, the endpoints refuse and
# the board hides them.

def _feature_on(property: str, key: str) -> bool:
	from frappe.utils import cint

	from kamra.settings import _enabled_modules, get_setting
	return "housekeeping" in _enabled_modules(property) and bool(cint(get_setting(property, key)))


def _require(property: str, key: str) -> None:
	if not _feature_on(property, key):
		frappe.throw(_("This is switched off in Settings, Housekeeping."))


def _wants(r: dict) -> tuple[str, str]:
	"""What each side says about the room, for a case's record."""
	return r["front_office"], f"{r['room_board']}, {r['housekeeping_status']}"


@frappe.whitelist()
@require_roles("Front Desk", HK_SUPERVISOR, "Hotel Admin", "Kamra Agent")
def room_discrepancies(property: str):
	"""Rooms where the front office and housekeeping disagree now (the night
	audit's room status check) that have no open case yet, and the open
	cases with their owner."""
	assert_property_access(property)
	if not _feature_on(property, "hk_discrepancy_cases"):
		return {"enabled": False, "detected": [], "cases": []}
	from kamra.night_audit import check_room_status
	cases = frappe.get_all(
		"Room Discrepancy", filters={"property": property, "status": "Open"},
		fields=["name", "room", "issue", "front_office", "housekeeping", "reservation",
		        "case_owner", "opened_by", "opened_on", "note"],
		order_by="opened_on asc")
	numbers = dict(frappe.get_all("Room", filters={"property": property},
	                              fields=["name", "room_number"], as_list=True))
	for c in cases:
		c["room_number"] = numbers.get(c.room, c.room)
	covered = {c.room for c in cases}
	detected = [r for r in check_room_status(property)["items"] if r["room_id"] not in covered]
	return {"enabled": True, "detected": detected, "cases": cases}


@frappe.whitelist(methods=["POST"])
@require_roles("Front Desk", HK_SUPERVISOR, "Hotel Admin")
@retry_lost_race(turn=asked_property)
def open_room_discrepancy(property: str, room: str, owner: str | None = None,
                          note: str = ""):
	"""Open a case for a room the front office and housekeeping disagree on,
	with an owner (default: whoever opens it). One open case per room."""
	from frappe.utils import now_datetime
	assert_property_access(property)
	_require(property, "hk_discrepancy_cases")
	if frappe.db.get_value("Room", room, "property") != property:
		frappe.throw(_("That room is not at this property."))
	if frappe.db.exists("Room Discrepancy", {"room": room, "status": "Open"}):
		frappe.throw(_("This room already has an open case."))
	from kamra.night_audit import check_room_status
	row = next((r for r in check_room_status(property)["items"] if r["room_id"] == room), None)
	if not row:
		frappe.throw(_("The front office and housekeeping agree on this room now."))
	fo, hk = _wants(row)
	doc = frappe.get_doc({
		"doctype": "Room Discrepancy", "property": property, "room": room,
		"issue": row["issue"], "front_office": fo, "housekeeping": hk,
		"reservation": row.get("reservation"), "status": "Open",
		"case_owner": owner or frappe.session.user, "opened_by": frappe.session.user,
		"opened_on": now_datetime(), "note": (note or "").strip()[:500] or None,
	})
	doc.flags.kamra_case = True
	doc.insert(ignore_permissions=True)
	from kamra.savings import log_action
	log_action("room_discrepancy_opened", "Room Discrepancy", doc.name, property,
	           rationale=f"Room {row['room']}: {row['issue']} (owner {doc.case_owner})")
	return {"case": doc.name, "owner": doc.case_owner}


@frappe.whitelist(methods=["POST"])
@require_roles("Front Desk", HK_SUPERVISOR, "Hotel Admin")
def close_room_discrepancy(case: str, reason: str):
	"""Close a room status case with what was found (the reason is required)."""
	from frappe.utils import now_datetime
	doc = frappe.get_doc("Room Discrepancy", case)
	assert_property_access(doc.property)
	if doc.status != "Open":
		frappe.throw(_("This case is already closed."))
	reason = (reason or "").strip()
	if not reason:
		frappe.throw(_("Say what was found - it closes the case on the record."))
	doc.update({"status": "Closed", "close_reason": reason[:500],
	            "closed_by": frappe.session.user, "closed_on": now_datetime()})
	doc.flags.kamra_case = True
	doc.save(ignore_permissions=True)
	from kamra.savings import log_action
	log_action("room_discrepancy_closed", "Room Discrepancy", doc.name, doc.property,
	           rationale=f"{doc.issue}: {reason}")
	return {"case": doc.name, "status": doc.status}


@frappe.whitelist(methods=["POST"])
@require_roles(HK_SUPERVISOR, "Hotel Admin")
@retry_lost_race(turn=property_of("Housekeeping Task", "task"))
def hk_fail_inspection(task: str, reason: str):
	"""A supervisor fails an inspection: the room goes back to Dirty and a
	re-clean is handed to the attendant whose clean failed. The reason is
	kept; it counts against that attendant's pass rate."""
	doc = frappe.get_doc("Housekeeping Task", task)
	assert_property_access(doc.property)
	if doc.task_type != "Inspection" or doc.status in ("Done", "Verified"):
		frappe.throw(_("Only an open inspection can be failed."))
	reason = (reason or "").strip()
	if not reason:
		frappe.throw(_("Say what failed - the attendant sees it on the re-clean."))
	doc.inspection_result = "Failed"
	doc.fail_reason = reason[:500]
	doc.status = "Done"  # closes the inspection; the room stays out of Ready
	doc.save(ignore_permissions=True)
	attendant = (frappe.db.get_value("Housekeeping Task", doc.clean_task, "assigned_to_user")
	             if doc.clean_task else None)
	reclean = None
	if frappe.db.get_value("Room", doc.room, "housekeeping_status") != "Out of Order":
		reclean = set_room_status(doc.room, "Dirty", job={
			"task_type": "Checkout Clean", "priority": "High", "reservation": doc.reservation,
			**({"assigned_to_user": attendant, "assignment_status": "Assigned"} if attendant else {}),
			"notes": _("Re-clean: inspection failed - {0}", lang=kept_lang()).format(reason)[:500]})
	from kamra.savings import log_action
	log_action("hk_inspection_failed", "Housekeeping Task", doc.name, doc.property,
	           rationale=f"{doc.room}: {reason}")
	return {"ok": True, "task": doc.name, "reclean": reclean}


def _minutes(a, b) -> float:
	return round(time_diff_in_seconds(get_datetime(b), get_datetime(a)) / 60, 1)


@frappe.whitelist()
@require_roles(HK_SUPERVISOR, "Hotel Admin", "Kamra Agent")
def hk_quality(property: str, from_date: str | None = None, to_date: str | None = None):
	"""Inspection pass rate and checkout-clean turn time (task made to task
	done, in minutes) by attendant and by room type, over inspections and
	cleans completed between the dates (default: the last 30 days)."""
	from frappe.utils import add_days, getdate, nowdate
	assert_property_access(property)
	if not _feature_on(property, "hk_quality_report"):
		return {"enabled": False}
	to_date = str(getdate(to_date or nowdate()))
	from_date = str(getdate(from_date or add_days(to_date, -30)))
	if (getdate(to_date) - getdate(from_date)).days > 366:
		frappe.throw(frappe._("Pick at most a year."))
	window = ("between", (f"{from_date} 00:00:00", f"{to_date} 23:59:59"))
	room_types = dict(frappe.get_all("Room", filters={"property": property},
	                                 fields=["name", "room_type"], as_list=True))
	cleans = {t.name: t for t in frappe.get_all(
		"Housekeeping Task",
		filters={"property": property, "task_type": ("!=", "Inspection"),
		         "status": ("in", ("Done", "Verified"))},
		fields=["name", "room", "task_type", "assigned_to_user", "creation", "completed_on"],
		limit_page_length=0)}
	inspections = frappe.get_all(
		"Housekeeping Task",
		filters={"property": property, "task_type": "Inspection",
		         "inspection_result": ("in", ("Passed", "Failed")), "completed_on": window},
		fields=["room", "clean_task", "inspection_result"], limit_page_length=0)
	rows: dict[tuple, dict] = {}

	def row(kind, key):
		return rows.setdefault((kind, key), {"inspected": 0, "passed": 0, "turns": []})

	for i in inspections:
		clean = cleans.get(i.clean_task) or {}
		for kind, key in (("attendant", clean.get("assigned_to_user") or ""),
		                  ("room_type", room_types.get(i.room) or "")):
			r = row(kind, key)
			r["inspected"] += 1
			r["passed"] += i.inspection_result == "Passed"
	for c in cleans.values():
		if c.task_type != "Checkout Clean" or not c.completed_on \
				or not (from_date <= str(getdate(c.completed_on)) <= to_date):
			continue
		turn = _minutes(c.creation, c.completed_on)
		for kind, key in (("attendant", c.assigned_to_user or ""),
		                  ("room_type", room_types.get(c.room) or "")):
			row(kind, key)["turns"].append(turn)
	names = dict(frappe.get_all("User", filters={"name": ("in", [k for (kind, k) in rows
	                                                              if kind == "attendant" and k] or [""])},
	                            fields=["name", "full_name"], as_list=True))
	out = {"attendant": [], "room_type": []}
	for (kind, key), r in sorted(rows.items(), key=lambda x: (x[0][0], x[0][1])):
		turns = r["turns"]
		out[kind].append({
			"key": key or None,
			"label": (names.get(key) or key) if kind == "attendant" else key,
			"inspected": r["inspected"], "passed": r["passed"],
			"pass_rate": round(100 * r["passed"] / r["inspected"], 1) if r["inspected"] else None,
			"cleans": len(turns),
			"avg_turn_minutes": round(sum(turns) / len(turns), 1) if turns else None,
		})
	return {"enabled": True, "from_date": from_date, "to_date": to_date, **out}
