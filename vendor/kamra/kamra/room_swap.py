"""Two guests who have not arrived yet swap rooms (Hotel Roosevelt, 82A).

Nothing is sold: each takes the room and the type the other had and keeps their own dates and price to the cent. So the
rules about selling (minimum and maximum nights, closed dates, a type sold over its rooms) do not stop a swap; what is
in the room does: another booking, a block, out of order, more people than it sleeps. Both bookings change or neither.
The hotel's admin only.
"""

import json
from html import unescape

import frappe
from frappe import _
from frappe.utils import add_days, cint, flt, formatdate, getdate, today

from kamra.authz import ADMIN, assert_property_access, require_perm, role_names
from kamra.lost_race import LOST, retry_lost_race, stay_property
from kamra.panel_language import kept_lang

_MONEY = ("amount_before_tax", "tax_amount", "amount_after_tax", "discount_amount", "over_capacity_charge")


def _changed() -> str:
	return _("One of the bookings changed while you were looking. Check it and try again.")


def _admin_only() -> None:
	from kamra.api import _is_admin
	if not _is_admin():
		frappe.throw(_("Not permitted - needs one of: {0}.").format(role_names(ADMIN)), frappe.PermissionError)


def _last(doc):
	"""The day the room is free again: a day-use stay takes its own day."""
	return max(getdate(doc.check_out_date), getdate(add_days(doc.check_in_date, 1)))


def _nights(doc) -> set[str]:
	from kamra.kamra.doctype.reservation.reservation import _nights_between
	return set(_nights_between(doc.check_in_date, _last(doc)))


def _to_come(doc) -> bool:
	"""Confirmed, without check-in, and not over."""
	from kamra.business_date import hotel_today
	return doc.status == "Confirmed" and _last(doc) > getdate(hotel_today(doc.property, today()))


@frappe.whitelist()
@require_perm("Reservation", "handle_stays")
def swap_candidates(property: str):
	_admin_only()
	assert_property_access(property)
	return _rows({"property": property, "status": "Confirmed"})


def _rows(filters: dict) -> list[dict]:
	"""The bookings as the screen shows them, by arrival and name; none that is over."""
	rows = frappe.get_all("Reservation", filters=filters, order_by="check_in_date asc, guest_name asc, name asc", fields=[
		"name", "property", "status", "guest_name", "check_in_date", "check_out_date", "adults", "children", "room",
		"room_type", "ota_room_type", "source", "channel", "amount_after_tax"])
	types = dict(frappe.get_all("Room Type", fields=["name", "room_type_name"], as_list=True))
	numbers = dict(frappe.get_all("Room", fields=["name", "room_number"], as_list=True))
	return [{
		"reservation": r.name, "guest_name": r.guest_name, "check_in_date": str(r.check_in_date),
		"check_out_date": str(r.check_out_date), "nights": (getdate(r.check_out_date) - getdate(r.check_in_date)).days,
		"adults": cint(r.adults), "children": cint(r.children), "room": r.room or None,
		"room_number": (numbers.get(r.room) or r.room) if r.room else None,
		"room_type_name": types.get(r.room_type) or r.room_type,
		# what the platform sold, when the hotel gave another type
		"sold_type_name": types.get(r.ota_room_type) or r.ota_room_type
			if r.ota_room_type and r.ota_room_type != r.room_type else None,
		"channel": (r.source == "OTA" and r.channel) or r.source, "amount_after_tax": flt(r.amount_after_tax),
	} for r in rows if _to_come(r)]


def _pair(reservation: str, other: str) -> tuple:
	"""Both bookings as they are now, held to the end: the property first, as every booking does, then the two in the
	order of their names. A booking or another swap for these rooms waits meanwhile."""
	from kamra.kamra.doctype.reservation.reservation import lock_property_for_inventory
	properties = {frappe.db.get_value("Reservation", name, "property") for name in (reservation, other)}
	for property in sorted(p for p in properties if p):
		assert_property_access(property)
	for property in sorted(p for p in properties if p):
		lock_property_for_inventory(property)
	docs = {name: frappe.get_doc("Reservation", name, for_update=True) for name in sorted({reservation, other})}
	for doc in docs.values():
		assert_property_access(doc.property)
	return docs[reservation], docs[other]


def _names(*docs) -> list[str]:
	"""The guests' names; with the booking's reference where two are the same."""
	plain = [(d.guest_name or d.name).strip() for d in docs]
	same = [n.casefold() for n in plain]
	return [f"{n} ({d.name})" if same.count(n.casefold()) > 1 else n for n, d in zip(plain, docs, strict=True)]


def _refusal(check) -> str | None:
	"""Why `check` refuses, or None."""
	from kamra.checkout import _plain
	try:
		check()
	except frappe.ValidationError as e:
		frappe.clear_last_message()
		return unescape(_plain(e))
	return None


def _put(doc, room: str, room_type: str, other_nights: set[str]) -> None:
	"""`doc` in the other one's room and type, at the price it has (as move_reservation with rate_mode="source")."""
	moved = room_type != doc.room_type
	back = _locks_there(doc, room_type) if moved else {}
	doc.room, doc.room_type = room, room_type
	doc.flags.kamra_room_swap = other_nights
	if moved or cint(doc.auto_price):
		doc.rate_lock_key = doc.rate_lock_key_for(doc.quote_inputs())
	if moved:
		doc.price_kept_for = doc.sold_as_key()  # later changes keep it
	if cint(doc.auto_price):
		back.pop("rate_lock_key", None)  # the one just worked out: another would price the stay again
	doc.update(back)


def _locks_there(doc, room_type: str) -> dict:
	"""What locked the price of `doc` when it was last in `room_type`, if nothing has touched it since the change of type
	that took it out: a swap made again leaves both exactly as they were."""
	for data in frappe.get_all("Version", filters={"ref_doctype": "Reservation", "docname": doc.name},
			order_by="creation desc", pluck="data"):
		changed = {c[0]: (c[1], c[2]) for c in json.loads(data or "{}").get("changed") or []}
		if "room_type" in changed:
			if changed["room_type"] != (room_type, doc.room_type):
				break
			return {f: changed[f][0] or None for f in ("rate_lock_key", "price_kept_for")
			        if f in changed and changed[f][1] == doc.get(f)}
	return {}


def _problems(a, b) -> list[str]:
	"""Everything that stops the swap, each with who and which night. The save checks it all again."""
	if a.name == b.name:
		return [_("Choose two different bookings.")]
	if a.property != b.property or not (_to_come(a) and _to_come(b)):
		return [_changed()]
	names = _names(a, b)
	roomless = [n for n, d in zip(names, (a, b), strict=True) if not d.room]
	if roomless:
		return [_("{0} has no room yet. Assign one from the booking.").format(n) for n in roomless]
	if a.room == b.room:
		return [_("Both already have the same room.")]
	return [*_not_in(a, b, names[0]), *_not_in(b, a, names[1])]


def _not_in(doc, other, who: str) -> list[str]:
	"""Why `doc` cannot take the room `other` has."""
	from kamra.notifications import room_no, room_type_name
	out, number, kind = [], room_no(other.room), room_type_name(other.room_type)

	def day(d) -> str:
		return formatdate(d, "dd/MM/yyyy")

	if other.room_type != doc.room_type:
		trial = frappe.get_doc("Reservation", doc.name)
		trial._doc_before_save = doc
		_put(trial, other.room, other.room_type, _nights(other))
		if said := _refusal(trial.validate_occupancy):
			cap = frappe.db.get_value("Room Type", other.room_type,
				["adults_capacity", "children_capacity", "max_total_occupants"], as_dict=True)
			sleeps = cint(cap.max_total_occupants) or cint(cap.adults_capacity) + cint(cap.children_capacity)
			people = cint(doc.adults) + max(0, cint(doc.children) - cint(doc.get("infants")))
			out.append(_("Room {0} ({1}) sleeps {2} and {3}'s booking is for {4}.").format(
				number, kind, sleeps, who, people) if people > sleeps else said)
		if said := _refusal(trial.validate_type_capacity):
			night = trial.flags.kamra_full_night
			out.append(_("No {0} rooms are left on {1}: {2} cannot move to that type.").format(
				kind, day(night), who) if night else said)

	if frappe.db.get_value("Room", other.room, "housekeeping_status") == "Out of Order":
		out.append(_("Room {0} is out of order.").format(number))
	for block in frappe.get_all("Room Block", filters={"room": other.room, "block_status": "Active",
			"from_date": ("<", str(_last(doc))), "to_date": (">", str(doc.check_in_date))},
			fields=["from_date", "to_date"], order_by="from_date asc"):
		out.append(_("Room {0} is blocked from {1} to {2}.").format(number, day(block.from_date), day(block.to_date)))
	for third in frappe.db.sql("""
			SELECT name, guest_name, check_in_date, check_out_date FROM `tabReservation`
			WHERE room = %(room)s AND name NOT IN %(two)s
			  AND status IN ('Confirmed', 'Checked In', 'Held', 'Pending Payment')
			  AND check_in_date < %(last)s
			  AND GREATEST(check_out_date, DATE_ADD(check_in_date, INTERVAL 1 DAY)) > %(first)s
			ORDER BY check_in_date FOR UPDATE""", {"room": other.room, "two": (doc.name, other.name),
			"first": doc.check_in_date, "last": _last(doc)}, as_dict=True):
		out.append(_("Room {0} is not free every night of {1}'s stay: {2} has it from {3} to {4}.").format(
			number, who, _names(third, doc, other)[0], day(third.check_in_date), day(third.check_out_date)))
	return out


def _notices(a, b) -> list[str]:
	"""Who changes type, and at what price they stay. For the desk only: the guest is told nothing (D of 28-12)."""
	from kamra.localization import money_text
	from kamra.notifications import room_type_name
	if a.room_type == b.room_type:
		return []
	out = []
	for who, doc, other in zip(_names(a, b), (a, b), (b, a), strict=True):
		said = (who, room_type_name(doc.room_type), room_type_name(other.room_type),
		        money_text(doc.property, doc.amount_after_tax))
		if _platform_collects(doc):
			out.append(_("{0} moves from {1} to {2} and keeps the price: {3}. {4} collects it: if it should be different, "
			             "charge the difference separately at the hotel.").format(*said, doc.get("channel") or "OTA"))
		else:
			out.append(_("{0} moves from {1} to {2} and keeps the price: {3}. If it should be different, change it from "
			             "the booking.").format(*said))
	return out


def _platform_collects(doc) -> bool:
	"""Whether "Change the total price" refuses this booking because of who collects its money: it is that screen's own
	answer (api._stay_total_blocker), which would be another if the hotel collected it."""
	from kamra.api import _stay_total_blocker
	from kamra.channel_payments import HOTEL
	at_hotel = frappe.get_doc("Reservation", doc.name)
	at_hotel.ota_collect = HOTEL
	return _stay_total_blocker(doc) != _stay_total_blocker(at_hotel)


def _money(doc) -> tuple:
	"""What the stay costs, whole and night by night."""
	return (*(flt(doc.get(f), 4) for f in _MONEY), *sorted(
		(str(getdate(n.stay_date)), flt(n.rate, 6), flt(n.gst_rate, 4), flt(n.meal_amount, 6))
		for n in doc.get("night_rates") or []))


def _swap(a, b) -> None:
	"""Both saved whole, with every check a save makes, or neither. The second steps aside in the database while the first
	takes its room, and is back in its place before its own save: what it had is what that save compares with."""
	had = {d.name: frappe._dict(room=d.room, room_type=d.room_type, nights=_nights(d), money=_money(d)) for d in (a, b)}

	def place(room: str, room_type: str) -> None:
		frappe.db.set_value("Reservation", b.name, {"room": room, "room_type": room_type}, update_modified=False)

	def take(doc, theirs) -> None:
		_put(doc, theirs.room, theirs.room_type, theirs.nights)
		doc.save(ignore_permissions=True, ignore_version=False)  # its history is read by _locks_there
		if _money(doc) != had[doc.name].money:
			frappe.throw(_("The price of {0}'s booking would change, so nothing was swapped.").format(
				doc.guest_name or doc.name))

	frappe.db.savepoint("kamra_room_swap")
	try:
		place(had[a.name].room, had[a.name].room_type)
		take(a, had[b.name])
		place(had[b.name].room, had[b.name].room_type)
		take(b, had[a.name])
		_keep_record(a, b, had)
	except LOST:
		raise  # the database already dropped it all
	except Exception:
		frappe.db.rollback(save_point="kamra_room_swap")
		raise


def _keep_record(a, b, had: dict) -> None:
	from kamra.notifications import room_no
	from kamra.savings import log_action
	for doc, other in ((a, b), (b, a)):
		was = had[doc.name]
		doc.add_comment("Comment", _("Rooms swapped with {0} ({1}): from room {2} to {3}. The price did not change.",
			lang=kept_lang()).format(other.guest_name or other.name, other.name, room_no(was.room), room_no(doc.room)))
		note = f"{was.room} → {doc.room}"  # as move_reservation writes it: rooms._parse_move reads it
		if was.room_type != doc.room_type:
			note += f" · {was.room_type} → {doc.room_type}"
		log_action("room_move", "Reservation", doc.name, doc.property,
		           rationale=f"{note} · rate: source · swapped with {other.name}")


@frappe.whitelist()
@require_perm("Reservation", "handle_stays")
@retry_lost_race(turn=stay_property)
def swap_preview(reservation: str, other: str):
	"""What stops the swap and what to know before it. With nothing against it, it is made and undone: what the save
	refuses is said here too."""
	from kamra.checkout import _NoTrace
	_admin_only()
	a, b = _pair(reservation, other)
	problems = _problems(a, b)
	if problems:
		return {"problems": problems, "notices": []}
	notices = _notices(a, b)
	with _NoTrace("kamra_room_swap_preview"):
		said = _refusal(lambda: _swap(a, b))
	return {"problems": [said] if said else [], "notices": [] if said else notices}


@frappe.whitelist(methods=["POST"])
@require_perm("Reservation", "handle_stays")
@retry_lost_race(turn=stay_property)
def swap_rooms(reservation: str, other: str, room_a: str | None = None, room_b: str | None = None):
	"""`room_a` and `room_b`: the rooms the screen showed for each. Refused if either booking is in another one by now."""
	_admin_only()
	a, b = _pair(reservation, other)
	if (a.room or "", b.room or "") != (room_a or "", room_b or ""):
		frappe.throw(_changed())
	problems = _problems(a, b)
	if problems:
		frappe.throw("\n".join(problems))
	_swap(a, b)
	rows = {r["reservation"]: r for r in _rows({"name": ("in", [a.name, b.name])})}
	return {"ok": True, "a": rows[a.name], "b": rows[b.name]}
