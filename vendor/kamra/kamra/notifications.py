"""The notification bell: one short line per thing a department should know.

Every notification belongs to a module (front desk, housekeeping, F&B...).
A person sees the modules their roles open - the same gates as the app
launcher (frontend/src/lib/apps.ts) - and only for modules the property
runs. Their own actions are left out: whoever made the booking doesn't need
telling. "Read" is one timestamp per person per property; anything newer
is unread. Rows older than KEEP_DAYS are deleted every night.

Its words are the front desk's language, not the language of whoever caused it
(a guest on the booking page, a background job): what record() gets as a
function is called in it (localization.desk_language).

Writing a notification is best effort - it never breaks the booking, order
or ticket that caused it."""

from __future__ import annotations

import frappe
from frappe import _
from frappe.utils import add_days, cint, flt, formatdate, get_datetime, getdate, now_datetime

from kamra.authz import ADMIN, assert_property_access, require_roles
from kamra.panel_language import speaking

KEEP_DAYS = 30

# who works in each module; admins see every module (mirrors apps.ts)
MODULE_ROLES = {
	"front-desk": {"Front Desk", "Night Auditor"},
	"housekeeping": {"Housekeeping", "Housekeeping Supervisor", "Front Desk"},
	"operations": {"Front Desk"},
	"fnb": {"Front Desk", "Finance", "F&B Manager"},
	"events": {"Front Desk", "Revenue Manager"},
	"finance": {"Finance", "Front Desk", "Night Auditor"},
	"revenue": {"Revenue Manager"},
}

STAFF = ("Front Desk", "Night Auditor", "Housekeeping", "Housekeeping Supervisor",
         "Finance", "F&B Manager", "Revenue Manager")


def in_desk_language(property: str, say) -> str:
	"""What `say` returns, translated for the front desk."""
	from kamra.localization import desk_language
	_("Room {0}")  # a background job sets its user's language on its first translation: before ours, not after
	with speaking(desk_language(property)):
		return say()


def record(property: str | None, module: str, subject, *,
           doctype: str | None = None, name: str | None = None,
           route: str | None = None, to_author: bool = False) -> None:
	"""Add one line to the bell of everyone working in `module`. `subject` is the
	line, or a function that returns it (called in the desk's language).
	`to_author`: also in the bell of whoever did what it tells, which leaves out
	one's own actions: money to give back, that a person alone on the shift would
	otherwise never hear of."""
	if not property or module not in MODULE_ROLES:
		return
	try:
		if callable(subject):
			subject = in_desk_language(property, subject)
		# the reference is plain text, not a link: a notification must never
		# stop its booking or task from being deleted
		line = frappe.get_doc({
			"doctype": "Kamra Notification", "property": property,
			"module": module, "subject": subject[:240],
			"reference_doctype": doctype, "reference_name": name,
			"route": route,
		}).insert(ignore_permissions=True)
		if to_author:
			# the bell tells one's own lines by their owner: this one is nobody's
			# (modified_by keeps who it was)
			line.db_set("owner", "Administrator", update_modified=False)
	except frappe.QueryDeadlockError:
		raise  # the whole transaction is gone, what it tells of included
	except Exception:
		# the subject names the guest ("Checked in - <guest>"): the title says
		# which bell, the trace leaves the guest out (HR-139)
		from kamra.privacy import guest_traceback
		frappe.log_error(title=f"Notification not recorded: {module}",
		                 message=guest_traceback((doctype, name) if doctype and name else None),
		                 reference_doctype=doctype, reference_name=name)


def room_no(room: str | None) -> str:
	"""The number staff know (204), not the record id (Naadi Stays-204)."""
	if not room:
		return ""
	return frappe.db.get_value("Room", room, "room_number") or room


def room_type_name(room_type: str | None) -> str:
	"""The name staff know (Triple), not the record id (HR-TRIPLE)."""
	return frappe.db.get_value("Room Type", room_type, "room_type_name") or room_type or ""


def _at(doc) -> str:
	return " - " + _("Room {0}").format(room_no(doc.room)) if doc.get("room") else ""


def _day(value) -> str:
	return formatdate(value, "dd/MM/yyyy")


def _dates(doc) -> str:
	return f"{_day(doc.check_in_date)} - {_day(doc.check_out_date)}"


def _money(property: str, amount) -> str:
	from kamra.localization import money_text
	return money_text(property, abs(flt(amount)))


def _flag(doc, name: str):
	return (doc.get("flags") or {}).get(name)


# --- what makes a notification ---------------------------------------------

# reservations that are only a question, not a booking yet
_NOT_BOOKED = {"Waitlist", "Inquiry", "Quoted"}
# a booking page checkout nobody has paid yet: most are never finished
_UNPAID = {"Pending Payment", "Held"}


def _web_checkout(doc, status: str) -> bool:
	return doc.get("source") == "Website" and status in _UNPAID


def _new_booking(doc) -> None:
	from kamra.business_date import booked_to_arrive_now

	def say():
		if booked_to_arrive_now(doc):  # they are on their way to the door
			return _("ARRIVING NOW - {0}, {1}").format(doc.guest_name, _dates(doc)) + _at(doc)
		return _("New booking - {0}, {1}").format(doc.guest_name, _dates(doc))

	record(doc.property, "front-desk", say,
	       doctype=doc.doctype, name=doc.name, route=f"/reservations?open={doc.name}")


def on_reservation_insert(doc, method=None):
	if doc.status in _NOT_BOOKED or _web_checkout(doc, doc.status):
		return
	if doc.status == "Requested" and _flag(doc, "kamra_from_channel"):
		_channel_request(doc)
		return
	_new_booking(doc)


def _channel_request(doc) -> None:
	"""A platform sold what Kamra could not confirm: the guest has a booking and
	the hotel has no room for it, or it came in another currency."""
	from kamra.channel_manager import OVERBOOKED

	def say():
		if OVERBOOKED in (doc.get("special_requests") or ""):
			return _("NO ROOM - {0} sold a booking to {1}, {2}, and there is no room left: find one, or settle it "
			         "with the platform.").format(doc.get("channel") or "OTA", doc.guest_name, _dates(doc))
		return _("To review - {0} sold a booking to {1}, {2}: it is in Booking requests.").format(
			doc.get("channel") or "OTA", doc.guest_name, _dates(doc))

	record(doc.property, "front-desk", say, doctype=doc.doctype, name=doc.name,
	       route=f"/reservations?open={doc.name}")


def channel_change(doc, before) -> None:
	"""A platform changed a booking: what, and from what. Told by
	kamra.channel_manager, which has another bell for a change that goes over
	what the hotel had."""
	def say():
		parts = []
		if any(getdate(before.get(f)) != getdate(doc.get(f)) for f in ("check_in_date", "check_out_date")):
			parts.append(_("dates {0} (before, {1})").format(_dates(doc), _dates(before)))
		if before.get("room_type") != doc.get("room_type"):
			names = [frappe.db.get_value("Room Type", x.get("room_type"), "room_type_name") or x.get("room_type")
			         for x in (doc, before)]
			parts.append(_("room type {0} (before, {1})").format(*names))
		people = [cint(x.get("adults")) + cint(x.get("children")) for x in (doc, before)]
		if people[0] != people[1]:
			parts.append(_("guests {0} (before, {1})").format(*people))
		totals = [flt(x.get("amount_after_tax"), 2) for x in (doc, before)]
		if abs(totals[0] - totals[1]) >= 0.01:
			parts.append(_("total {0} (before, {1})").format(*(_money(doc.property, x) for x in totals)))
		return _("{0} changed the booking of {1}: {2}").format(
			doc.get("channel") or "OTA", doc.guest_name, "; ".join(parts)) if parts else ""

	text = in_desk_language(doc.property, say)
	if text:
		record(doc.property, "front-desk", text, doctype=doc.doctype, name=doc.name,
		       route=f"/reservations?open={doc.name}")


def on_reservation_update(doc, method=None):
	before = doc.get_doc_before_save()
	if not before:
		return
	if before.status == doc.status:
		return
	route = f"/reservations?open={doc.name}"
	if doc.status == "Confirmed" and _web_checkout(doc, before.status):
		_new_booking(doc)
	elif doc.status == "Cancelled":
		# a checkout that lapsed was never told, and the assistant tells its own
		if _web_checkout(doc, before.status) or _flag(doc, "kamra_assistant_change"):
			return
		record(doc.property, "front-desk", lambda: _("Booking cancelled - {0}, {1}").format(doc.guest_name, _dates(doc)),
		       doctype=doc.doctype, name=doc.name, route=route)
	elif doc.status == "Checked In":
		record(doc.property, "front-desk", lambda: _("Checked in - {0}").format(doc.guest_name) + _at(doc),
		       doctype=doc.doctype, name=doc.name, route=route)
	elif doc.status == "Checked Out":
		record(doc.property, "front-desk", lambda: _("Checked out - {0}").format(doc.guest_name) + _at(doc),
		       doctype=doc.doctype, name=doc.name, route=route)
		if doc.get("room"):
			record(doc.property, "housekeeping",
			       lambda: _("Room {0} is empty - needs cleaning").format(room_no(doc.room)),
			       # the board housekeeping opens; /room-board is not theirs (apps.ts)
			       doctype="Room", name=doc.room, route="/housekeeping-board")


def on_housekeeping_task_insert(doc, method=None):
	if doc.flags.no_bell:
		return  # one line tells them all (kamra.housekeeping.dirty_occupied_rooms)
	record(doc.property, "housekeeping", lambda: _("New task: {0}").format(_(doc.task_type)) + _at(doc),
	       doctype=doc.doctype, name=doc.name, route="/housekeeping")


def on_laundry_order_insert(doc, method=None):
	who = doc.get("guest_name") or doc.get("house_label") or ""
	record(doc.property, "housekeeping",
	       lambda: _("Laundry to collect") + _at(doc) + (f" ({who})" if who else ""),
	       doctype=doc.doctype, name=doc.name, route="/laundry")


def _where(doc, other: str = "") -> str:
	if doc.get("room"):
		return _("Room {0}").format(room_no(doc.room))
	if doc.get("table_no"):
		return _("Table {0}").format(doc.table_no)
	return other


def on_pos_order_insert(doc, method=None):
	# the till's own orders already chime on the kitchen screen; tell the
	# team about the ones that arrive from elsewhere (guest QR, agent, phone)
	# and every room service / delivery order
	if doc.get("source") in (None, "", "Manual") and \
			doc.get("order_type") not in ("Room Service", "Delivery"):
		return

	def say():
		kind = _(doc.get("order_type") or "Food")
		return " - ".join(x for x in (_("New order: {0}").format(kind), _where(doc)) if x)

	record(doc.property, "fnb", say, doctype=doc.doctype, name=doc.name, route="/kitchen")


def _banquet(doc) -> None:
	def say():
		what = doc.get("event_name") or _(doc.get("event_type") or "Event")
		return _("Banquet - {0}: {1}, {2}").format(_(doc.status), what, _day(doc.event_date))

	record(doc.property, "events", say, doctype=doc.doctype, name=doc.name, route=f"/banquet/{doc.name}")


def on_venue_booking_insert(doc, method=None):
	_banquet(doc)


def on_venue_booking_update(doc, method=None):
	before = doc.get_doc_before_save()
	if not before or before.status == doc.status or doc.status not in ("Confirmed", "Cancelled"):
		return
	_banquet(doc)


def on_service_ticket_insert(doc, method=None):
	if _flag(doc, "kamra_told"):
		return  # its own bell already says it
	record(doc.property, "operations", lambda: _("New request: {0}").format(doc.subject) + _at(doc),
	       doctype=doc.doctype, name=doc.name, route="/tickets")


def on_service_ticket_update(doc, method=None):
	before = doc.get_doc_before_save()
	if not before or before.status == doc.status or doc.status != "Resolved":
		return
	record(doc.property, "operations", lambda: _("Request resolved: {0}").format(doc.subject) + _at(doc),
	       doctype=doc.doctype, name=doc.name, route="/tickets")


def on_housekeeping_task_update(doc, method=None):
	before = doc.get_doc_before_save()
	if not before or before.status == doc.status or doc.status not in ("Done", "Verified"):
		return

	def say():
		text = _("{0}: checked") if doc.status == "Verified" else _("{0}: done")
		return text.format(_(doc.task_type)) + _at(doc)

	record(doc.property, "housekeeping", say, doctype=doc.doctype, name=doc.name, route="/housekeeping")


def _payment_line(doc, p, who: str) -> str:
	money = " ".join(x for x in (_money(doc.property, p.amount), _(p.mode) if p.get("mode") else "") if x)
	kind = p.get("payment_kind") or "Payment"
	if kind == "Refund":
		return _("Refund - {0} - {1}").format(money, who)
	if kind == "Security Deposit":
		return _("Security deposit received - {0} - {1}").format(money, who)
	return _("Payment received - {0} - {1}").format(money, who)


def on_folio_update(doc, method=None):
	"""New payment, refund or hand-posted charge on a bill. The night audit's
	nightly room charges are left out (auto_posted), or the bell would list
	every room every night."""
	before = doc.get_doc_before_save()
	if not before:
		return
	route = f"/billing/{doc.name}"
	who = doc.get("guest_name") or doc.get("bill_to_name") or doc.name
	old_pay = {r.name for r in before.get("payments") or []}
	for p in doc.get("payments") or []:
		if p.name in old_pay:
			continue
		record(doc.property, "finance", lambda p=p: _payment_line(doc, p, who),
		       doctype=doc.doctype, name=doc.name, route=route)
	old_charge = {r.name for r in before.get("charges") or []}
	for c in doc.get("charges") or []:
		if c.name in old_charge or c.get("auto_posted") or c.get("charge_type") == "Opening Balance":
			continue
		record(doc.property, "finance", lambda c=c: _("Charge posted - {0} {1} - {2}").format(
			c.get("description") or _(c.get("charge_type") or "Charge"),
			_money(doc.property, c.get("total") or c.get("amount")), who),
		       doctype=doc.doctype, name=doc.name, route=route)


def _all_prepared(order) -> bool:
	live = [i for i in order.get("items") or [] if not i.get("voided")]
	return bool(live) and all(i.get("kot_status") == "Prepared" for i in live)


def on_pos_order_update(doc, method=None):
	"""The kitchen has finished every dish on the order: tell the floor."""
	before = doc.get_doc_before_save()
	if not before or _all_prepared(before) or not _all_prepared(doc):
		return

	def say():
		ready = _("Order ready") + (f" (KOT {doc.kot_no})" if doc.get("kot_no") else "")
		where = _where(doc, doc.get("customer_name") or _(doc.get("order_type") or ""))
		return " - ".join(x for x in (ready, where) if x)

	record(doc.property, "fnb", say, doctype=doc.doctype, name=doc.name, route="/pos")


def on_ingredient_ledger_insert(doc, method=None):
	"""A new ledger line: tell the kitchen if it took today's stock to its
	minimum. A back-dated line says how much it changed today's figure, which
	a later stock take may have made nothing."""
	flags = getattr(doc, "flags", None) or {}
	low_stock_crossed(
		doc.property, doc.get("outlet"), doc.get("ingredient"),
		flags.get("stock_effect", doc.get("qty_change")) or 0,
		flags.get("on_hand", doc.get("balance_after")) or 0)


def low_stock_crossed(property: str, outlet: str, ingredient: str,
                      change: float, on_hand: float) -> None:
	"""Stock just fell to or below its minimum (par level). Only the move that
	crosses the line tells; the sales after it stay quiet."""
	if change >= 0 or not outlet:
		return
	par = frappe.db.get_value("Ingredient Stock", f"{outlet}::{ingredient}", "par_level")
	if not par or on_hand > par or on_hand - change <= par:
		return
	name, uom = frappe.db.get_value("Ingredient", ingredient,
	                                ["ingredient_name", "uom"]) or (ingredient, "")
	left = f"{on_hand:g} {uom or ''}".strip()
	record(property, "fnb",
	       lambda: _("Low stock - {0}: {1} left (minimum {2})").format(name or ingredient, left, f"{par:g}"),
	       doctype="Ingredient", name=ingredient, route="/inventory")


# rates: a revenue manager should hear when a price moves
_ROOM_TYPE_PRICES = ("base_price", "single_occupancy_price", "extra_adult_price",
                     "extra_bed_price", "child_price")


def on_room_type_update(doc, method=None):
	before = doc.get_doc_before_save()
	if not before:
		return
	label = doc.get("room_type_name") or doc.name
	for f in _ROOM_TYPE_PRICES:
		old, new = before.get(f) or 0, doc.get(f) or 0
		if old != new:
			record(doc.property, "revenue",
			       lambda f=f, old=old, new=new: _("Price changed - {0} {1}: {2} to {3}").format(
				       label, _(doc.meta.get_label(f) or f), _money(doc.property, old), _money(doc.property, new)),
			       doctype=doc.doctype, name=doc.name, route="/room-types")


def on_season_change(doc, method=None):
	"""A date-range rate added or edited (also the agent's set_room_rate)."""
	if method == "on_update" and doc.get_doc_before_save() is None:
		return  # the insert already told
	if method == "on_update":
		before = doc.get_doc_before_save()
		keys = ("adjustment_type", "adjustment_value", "start_date", "end_date",
		        "room_type", "disabled")
		if all(before.get(k) == doc.get(k) for k in keys):
			return

	def say():
		rt = (frappe.db.get_value("Room Type", doc.room_type, "room_type_name") or doc.room_type
		      if doc.get("room_type") else "")
		text = _("Rate added") if method == "after_insert" else _("Rate changed")
		return " - ".join(x for x in (text, rt, f"{_day(doc.start_date)} - {_day(doc.end_date)}") if x)

	record(doc.property, "revenue", say, doctype=doc.doctype, name=doc.name, route="/rate-calendar")


def on_rate_plan_update(doc, method=None):
	before = doc.get_doc_before_save()
	if not before or (before.get("modifier_type") == doc.get("modifier_type")
	                  and before.get("modifier_value") == doc.get("modifier_value")):
		return
	record(doc.property, "revenue",
	       lambda: _("Rate plan changed - {0}").format(doc.get("rate_plan_name") or doc.name),
	       doctype=doc.doctype, name=doc.name, route="/rate-plans")


# called from code that writes with set_value, where no hook runs

def room_out_of_order(property: str, room: str) -> None:
	record(property, "housekeeping", lambda: _("Room {0} marked out of order").format(room_no(room)),
	       doctype="Room", name=room, route="/housekeeping-board")


def no_show(res) -> None:
	record(res.property, "front-desk", lambda: _("No-show - {0}").format(res.guest_name),
	       doctype="Reservation", name=res.name, route=f"/reservations?open={res.name}")


# --- the bell ----------------------------------------------------------------

def _seen_key(property: str) -> str:
	return f"kamra_bell_seen:{property}"


def visible_modules(property: str, user: str | None = None) -> list[str]:
	"""The modules whose notifications this person sees on this property."""
	from kamra.api import running_modules

	roles = set(frappe.get_roles(user))
	running = running_modules(property)
	admin = bool(roles & set(ADMIN))
	return [m for m in MODULE_ROLES
	        if m in running and (admin or roles & MODULE_ROLES[m])]


def _routes(value) -> list[str]:
	"""A list of route prefixes from the desk (JSON or a list); anything else: none."""
	if isinstance(value, str):
		try:
			value = frappe.parse_json(value)
		except ValueError:
			return []
	if not isinstance(value, list):
		return []
	return [r for r in value[:500] if isinstance(r, str) and r.startswith("/")]


def _under(path: str, prefix: str) -> bool:
	"""As the desk's deskPanel.ts `under`: "/" only exact, else the page or below it."""
	if prefix == "/":
		return path == "/"
	return path == prefix or path.startswith(prefix if prefix.endswith("/") else prefix + "/")


def left_out(route: str | None, hide: list[str], keep: list[str]) -> bool:
	"""Does the desk's panel leave this notification's address out of the
	person's menu? The longest of `hide` and `keep` covering it decides, as
	deskPanel.ts pathHidden does (the desk sends both: hiddenRoutes)."""
	if not route or not hide:
		return False
	path = route.split("?", 1)[0].split("#", 1)[0] or "/"
	best, hidden = -1, False
	for prefixes, says in ((hide, True), (keep, False)):
		for p in prefixes:
			if len(p) > best and _under(path, p):
				best, hidden = len(p), says
	return hidden


@frappe.whitelist()
@require_roles(*STAFF)
def bell(property: str, limit: int = 40, module: str | None = None,
         hide=None, keep=None) -> dict:
	"""What this person hasn't opened yet, newest first, and how many in all
	(`unread`) and per module (`counts`). `module`: the lines of that one only,
	so a quiet department's are not behind a busy one's. An opened notification
	leaves the list (open_one); "Mark all read" clears everything up to now
	(mark_read). `hide`/`keep`: the addresses the property's desk panel leaves
	out of this person's menu (left_out) - those lines are not listed, counted
	or rung: they would only open on the "not in this property's menu" notice."""
	assert_property_access(property)
	user = frappe.session.user
	modules = visible_modules(property, user)
	if not modules:
		return {"modules": [], "unread": 0, "counts": {}, "items": []}
	filters = [["property", "=", property], ["module", "in", modules]]
	if user != "Administrator":
		filters.append(["owner", "!=", user])  # not your own actions (but record's to_author)
	seen = frappe.defaults.get_user_default(_seen_key(property))
	if seen:
		filters.append(["creation", ">", get_datetime(seen)])
	opened = frappe.get_all("Kamra Notification Read",
	                        filters={"user": user, "property": property},
	                        pluck="notification")
	if opened:
		filters.append(["name", "not in", opened])
	limit = min(cint(limit) or 40, 100)
	hide, keep = _routes(hide), _routes(keep)
	counts = {}
	if hide:
		# the panel's cut is by address, which a count can't filter: every
		# unread line (30 days at most, purge_old), weighed here
		rows = [r for r in frappe.get_all(
			"Kamra Notification", filters=filters,
			fields=["name", "module", "subject", "route", "creation"], order_by="creation desc")
			if not left_out(r.route, hide, keep)]
		for r in rows:
			counts[r.module] = counts.get(r.module, 0) + 1
		rows = [r for r in rows if module not in modules or r.module == module][:limit]
	else:
		for m in modules:
			n = frappe.db.count("Kamra Notification", [*filters, ["module", "=", m]])
			if n:
				counts[m] = n
		rows = frappe.get_all(
			"Kamra Notification", filters=[*filters, ["module", "=", module]] if module in modules else filters,
			fields=["name", "module", "subject", "route", "creation"],
			order_by="creation desc", limit_page_length=limit)
	now = now_datetime()
	for r in rows:
		# seconds ago, so the browser's clock and time zone don't matter
		r["age"] = max(int((now - get_datetime(r.pop("creation"))).total_seconds()), 0)
	return {"modules": modules, "unread": sum(counts.values()), "counts": counts, "items": rows}


@frappe.whitelist(methods=["POST"])
@require_roles(*STAFF)
def open_one(property: str, notification: str) -> dict:
	"""This person opened one notification: it leaves their list only."""
	assert_property_access(property)
	user = frappe.session.user
	if frappe.db.exists("Kamra Notification", {"name": notification, "property": property}) \
			and not frappe.db.exists("Kamra Notification Read",
			                         {"notification": notification, "user": user}):
		frappe.get_doc({"doctype": "Kamra Notification Read", "notification": notification,
		                "user": user, "property": property}).insert(ignore_permissions=True)
	return {"ok": True}


@frappe.whitelist(methods=["POST"])
@require_roles(*STAFF)
def mark_read(property: str) -> dict:
	"""Everything up to now counts as read for this person."""
	assert_property_access(property)
	frappe.defaults.set_user_default(_seen_key(property), str(now_datetime()))
	# the per-notification marks before now are no longer needed
	frappe.db.delete("Kamra Notification Read",
	                 {"user": frappe.session.user, "property": property})
	return {"ok": True}


def purge_old() -> None:
	"""Nightly: drop notifications older than KEEP_DAYS, and who opened them."""
	cutoff = add_days(now_datetime(), -KEEP_DAYS)
	frappe.db.delete("Kamra Notification", {"creation": ("<", cutoff)})
	frappe.db.delete("Kamra Notification Read", {"creation": ("<", cutoff)})
