# Copyright (c) 2026, HeyKoala and contributors
# For license information, please see license.txt

"""Single source of truth for sellable inventory (ADR-003 / ADR-004).

All consumers — public search, desk calendar, CRS, MCP, ARI — should eventually
call ``availability()`` rather than re-implementing room/type SQL.
"""

from __future__ import annotations

from collections import defaultdict
from typing import Any

import frappe
from frappe.utils import add_days, date_diff, getdate

# Single source: kamra.reservation_state (ADR-006).
from kamra.reservation_state import EXPECTED_STATUSES, LIVE_STATUSES


def left_out(exclude) -> dict:
	"""The filter that leaves `exclude` out of a count of stays: one reservation's
	name, or several (the rooms of one booking made together); {} for none."""
	if not exclude:
		return {}
	if isinstance(exclude, (list, tuple, set)):
		return {"name": ("not in", sorted(exclude))}
	return {"name": ("!=", exclude)}


def availability(
	property: str,
	*,
	siu: str | None = None,
	room_type: str | None = None,
	check_in_date: str,
	check_out_date: str,
	include_reasons: bool = False,
	exclude: str | None = None,
) -> list[dict[str, Any]]:
	"""Return sellable capacity for one SIU, all SIUs of a room type, or all
	active SIUs on the property for the date range. `exclude` is a reservation
	left out of the count (the one being replaced or moved).

	Each row:
	  {
	    "siu": name,
	    "unit_name": ...,
	    "unit_kind": ...,
	    "room_type": ...,
	    "competition_group": ...,
	    "sellable": 0|1,              # for the whole stay (all nights)
	    "sellable_per_night": [1,0,…],
	    "blocked": [{date, reason, reference}] if include_reasons
	  }
	"""
	_assert_dates(check_in_date, check_out_date)
	units = _load_units(property, siu=siu, room_type=room_type)
	if not units:
		return []

	nights = _nights(check_in_date, check_out_date)
	bookings = _load_bookings(property, check_in_date, check_out_date, exclude)
	blocks = _load_room_blocks(property, check_in_date, check_out_date)

	# Pre-index bookings / blocks by room and by room_type for competition.
	by_room = defaultdict(list)
	by_room_type = defaultdict(list)
	for b in bookings:
		if b.get("room"):
			by_room[b["room"]].append(b)
		if b.get("room_type"):
			by_room_type[b["room_type"]].append(b)

	# Competition state per night per group (ADR-004).
	group_state = _competition_state(units, bookings, nights)
	# Villa <-> room lockout per night, whether or not the units share a
	# competition group (the same rule validate_villa_lockout enforces).
	villa_lock = _villa_lockout_state(bookings, nights)

	out = []
	for unit in units:
		row = _unit_availability(
			unit,
			nights,
			by_room=by_room,
			by_room_type=by_room_type,
			blocks=blocks,
			group_state=group_state,
			include_reasons=include_reasons,
			villa_lock=villa_lock,
		)
		out.append(row)
	return out


def sellable_count(
	property: str,
	room_type: str,
	check_in_date: str,
	check_out_date: str,
) -> int:
	"""How many SIUs of this room type are free for the whole stay.

	Used as a drop-in for ``len(_available_rooms_raw(...))`` style callers
	while migration to SIU is in progress.
	"""
	rows = availability(
		property,
		room_type=room_type,
		check_in_date=check_in_date,
		check_out_date=check_out_date,
	)
	return sum(1 for r in rows if r["sellable"])


def has_active_sius(property: str, room_type: str | None = None) -> bool:
	"""True when Sellable Unit inventory is wired for this property / type."""
	if not frappe.db.exists("DocType", "Sellable Unit"):
		return False
	filters: dict[str, Any] = {"property": property, "is_active": 1}
	if room_type:
		filters["room_type"] = room_type
	return bool(frappe.db.exists("Sellable Unit", filters))


def capacity_by_night(
	property: str,
	room_type: str,
	start_date: str,
	end_date: str,
	exclude: str | None = None,
) -> list[int]:
	"""Sellable SIU count per night in [start, end). Empty if no SIUs."""
	if not has_active_sius(property, room_type):
		return []
	rows = availability(
		property,
		room_type=room_type,
		check_in_date=start_date,
		check_out_date=end_date,
		exclude=exclude,
	)
	if not rows:
		return []
	nights = len(rows[0]["sellable_per_night"])
	return [
		sum(1 for r in rows if r["sellable_per_night"][i])
		for i in range(nights)
	]


def unsold_by_night(
	property: str,
	room_type: str,
	nights: list,
	for_group: str | None = None,
	allowance: bool = True,
	exclude: str | None = None,
) -> list[int] | None:
	"""How many more stays of the type could be saved on each night: rooms in
	service plus the overbooking allowance, less every live stay of the type -
	with a room number or without - and the rooms group blocks hold. It is the
	count Reservation.validate_type_capacity holds a new stay to. Pass
	allowance=False for the rooms alone, and `exclude` to leave one stay out
	of the count. None when the type has no rooms to count."""
	from kamra.group_blocks import block_hold_by_night
	from kamra.kamra.doctype.reservation.reservation import (
		countable_rooms,
		overbooking_allowance,
		rooms_out_of_sale,
	)

	total = countable_rooms(property, room_type)
	if not total:
		return None
	nights = [str(getdate(n)) for n in nights]
	pct = overbooking_allowance(property, room_type) if allowance else 0
	out = rooms_out_of_sale(room_type, nights)
	held = block_hold_by_night(property, room_type, nights, for_group=for_group)
	stays = frappe.get_all(
		"Reservation",
		filters={
			"room_type": room_type,
			"status": ("in", list(LIVE_STATUSES)),
			"check_in_date": ("<=", nights[-1]),
			# >= so a day-use stay on the first night is read too
			"check_out_date": (">=", nights[0]),
			**left_out(exclude),
		},
		fields=["check_in_date", "check_out_date"],
	)
	return [
		max(0, int((total - out[night]) * (1 + pct / 100))
		    - held.get(night, 0)
		    - sum(1 for stay in stays if _covers(stay, night)))
		for night in nights
	]


def cap_to_unsold(
	property: str,
	room_type: str,
	check_in_date: str,
	check_out_date: str,
	free: int,
	for_group: str | None = None,
) -> int:
	"""``free`` physical rooms, never more than the type has left to sell on its
	busiest night. A stay with no room number leaves every physical room free
	but is sold all the same."""
	left = unsold_by_night(
		property, room_type, _nights(check_in_date, check_out_date), for_group
	)
	return free if left is None else min(free, *left)


def stays_left(
	property: str,
	room_type: str,
	check_in_date: str,
	check_out_date: str,
	exclude: str | None = None,
	for_group: str | None = None,
) -> int:
	"""How many more stays of the type can be sold online for these dates,
	each night counted on its own, as the calendar and the channels count:
	stays that overlap like stairs leave a room every night though no single
	room is free all along, and saving the stay without a room number is
	accepted. Never more than the rooms that could take the whole stay once
	the stays still to arrive are given other rooms: a room out of order, or
	on some night blocked or with its guest in house, cannot; and the stays
	already sold need rooms of their own too (_stays_that_fit). `exclude` is a
	reservation left out of the count (the one being replaced or moved), or the
	names of several (the rooms of one booking made together: left_out).
	`for_group`: a group whose own block does not count."""
	from kamra.group_blocks import block_hold_by_night
	from kamra.kamra.doctype.reservation.reservation import villa_lockout_conflict

	if villa_lockout_conflict(property, room_type, check_in_date, check_out_date,
	                          exclude=exclude):
		return 0
	nights = _nights(check_in_date, check_out_date)
	free, whole = _rooms_by_night(property, room_type, nights, exclude)
	if has_active_sius(property, room_type):
		free = capacity_by_night(property, room_type, check_in_date, check_out_date,
		                         exclude=exclude)
	if not free:
		return 0
	held = block_hold_by_night(property, room_type, nights, for_group=for_group)
	left = min(n - held.get(night, 0) for night, n in zip(nights, free))
	if whole is not None:
		left = min(left, whole)
	unsold = unsold_by_night(property, room_type, nights, for_group=for_group, exclude=exclude)
	left = max(0, left if unsold is None else min(left, *unsold))
	if left and whole is not None and whole < len(_rooms_in_service(property, room_type)):
		left = _stays_that_fit(property, room_type, nights, exclude, left)
	return left


def _rooms_in_service(property: str, room_type: str) -> list[str]:
	return frappe.get_all("Room", pluck="name", filters={
		"property": property, "room_type": room_type,
		"housekeeping_status": ("!=", "Out of Order")})


def _span(stay) -> tuple:
	"""[arrival, departure) as dates; a day-use stay takes its one day."""
	ci, co = getdate(stay.check_in_date), getdate(stay.check_out_date)
	return ci, max(co, getdate(add_days(ci, 1)))


def _stays_that_fit(
	property: str, room_type: str, nights: list[str], exclude: str | None, most: int
) -> int:
	"""Of `most` more stays for all these nights, how many leave every stay in
	one room from arrival to departure. Counting by night is not enough when
	a room is blocked, or has its guest in house, on only some of them: a stay
	already sold may need the same room the new one does. Guests in house and
	blocks stay where they are; the stays to come may be given other rooms.
	When the stays already sold do not fit by themselves, or it takes too long
	to tell, the count by night stands."""
	rooms = {room: [] for room in _rooms_in_service(property, room_type)}
	new = (getdate(nights[0]), getdate(add_days(nights[-1], 1)))
	sold = [_span(b) for b in _load_bookings(property, *new, exclude) if b.status != "Checked In"
	        and (b.room in rooms or (not b.room and b.room_type == room_type))]
	start, end = min(s[0] for s in [new, *sold]), max(s[1] for s in [new, *sold])
	for b in _load_bookings(property, start, end, exclude):
		if b.status == "Checked In" and b.room in rooms:
			rooms[b.room].append(_span(b))
	for room, blocks in _load_room_blocks(property, start, end).items():
		if room in rooms:
			rooms[room] += [(getdate(b.from_date), getdate(b.to_date)) for b in blocks]
	closed = list(rooms.values())
	if not stays_fit(closed, sold):
		return most
	fit = 0
	while fit < most and stays_fit(closed, sold + [new] * (fit + 1)) is not False:
		fit += 1
	return fit


def stays_fit(closed: list[list[tuple]], stays: list[tuple], tries: int = 3000) -> bool | None:
	"""Whether each stay [from, to) can have one room for all its nights, when
	room i cannot be used in the periods closed[i]. None after `tries` steps
	without an answer."""
	stays = sorted(stays)
	dead, steps = set(), 0

	def place(i: int, until: list) -> bool | None:
		"""Rooms for stays[i:], room r being taken until until[r]."""
		nonlocal steps
		if i == len(stays):
			return True
		steps += 1
		if steps > tries:
			return None
		ci, co = stays[i]
		# what matters of each room from here on: rooms alike are one choice
		rooms = [(max(until[r], ci), tuple(sorted(p for p in closed[r] if p[1] > ci)))
		         for r in range(len(closed))]
		state = (i, tuple(sorted(rooms)))
		if state in dead:
			return False
		choices = {}
		for r, (free_from, periods) in enumerate(rooms):
			if free_from <= ci and all(co <= a for a, _b in periods):
				choices.setdefault(periods, r)
		# the room that closes soonest first: the others can take longer stays
		for periods in sorted(choices, key=lambda p: (not p, p)):
			r = choices[periods]
			got = place(i + 1, [*until[:r], co, *until[r + 1:]])
			if got is not False:
				return got
		dead.add(state)
		return False

	return place(0, [getdate("1900-01-01")] * len(closed))


def _rooms_by_night(
	property: str, room_type: str, nights: list[str], exclude: str | None
) -> tuple[list[int], int | None]:
	"""The type's rooms with nobody in them on each night, and how many no
	block and no guest in house keeps from the whole range (None for a type
	with no rooms of its own)."""
	if not frappe.db.exists("Room", {"property": property, "room_type": room_type}):
		return [], None
	rooms = set(_rooms_in_service(property, room_type))
	end = str(add_days(nights[-1], 1))
	taken: dict[str, set] = {night: set() for night in nights}
	fixed = set()
	for b in _load_bookings(property, nights[0], end, exclude):
		if b.room in rooms:
			covered = [night for night in nights if _covers(b, night)]
			for night in covered:
				taken[night].add(b.room)
			if covered and b.status == "Checked In":
				fixed.add(b.room)
	for room, blocks in _load_room_blocks(property, nights[0], end).items():
		if room in rooms:
			fixed.add(room)
			for block in blocks:
				for night in nights:
					if str(block.from_date) <= night < str(block.to_date):
						taken[night].add(room)
	return [len(rooms) - len(taken[night]) for night in nights], len(rooms - fixed)


def ready_rooms(
	property: str,
	room_type: str,
	check_in_date: str,
	check_out_date: str,
	exclude: str | list | None = None,
) -> list[str]:
	"""The rooms of the type somebody can walk into right now and keep for the
	whole stay: free every night of it, clean, with nobody in them and not
	awaited (api.awaited_rooms). Less one
	for each stay of the type that is still to arrive without a room number and
	has the first night: it was promised one of them. Never more than the stays
	left to sell. `exclude`: as in stays_left (the guest's own unpaid booking)."""
	from kamra.api import _available_rooms_raw, awaited_rooms, in_house_rooms
	from kamra.group_blocks import block_hold
	from kamra.turnover import READY_STATUSES

	stay = (property, room_type, check_in_date, check_out_date)
	find = available_rooms_via_siu if has_active_sius(property, room_type) else _available_rooms_raw
	taken = in_house_rooms(property) | awaited_rooms(property, exclude)
	ready = [r["name"] for r in find(*stay, exclude=exclude)
	         if r["housekeeping_status"] in READY_STATUSES and r["name"] not in taken]
	if not ready:
		return []
	to_come = frappe.db.count("Reservation", {
		"property": property, "room_type": room_type, "status": ("in", EXPECTED_STATUSES),
		"room": ("is", "not set"), "check_in_date": ("<=", check_in_date), "check_out_date": (">", check_in_date),
		**left_out(exclude)})
	free = min(len(ready) - to_come - block_hold(*stay), stays_left(*stay, exclude=exclude))
	return ready[:max(0, free)]


def free_to_sell(
	property: str,
	room_type: str,
	check_in_date: str,
	check_out_date: str,
	for_group: str | None = None,
	ready_now: int = 0,
) -> int:
	"""How many stays of the type can still be sold for these dates: its free
	rooms, never more than it has left to sell. A whole-villa type with no
	rooms of its own is one thing to sell - the property - unless one of the
	member rooms is booked. Pass ready_now=1 for a guest taking the room now."""
	from kamra.api import free_rooms
	from kamra.kamra.doctype.reservation.reservation import (
		uses_member_rooms,
		villa_lockout_conflict,
	)

	if not uses_member_rooms(property, room_type):
		free = len(free_rooms(property, room_type, check_in_date,
		                      check_out_date, group_booking=for_group,
		                      ready_now=ready_now))
	elif villa_lockout_conflict(property, room_type, check_in_date, check_out_date):
		return 0
	else:
		free = 1
	return cap_to_unsold(property, room_type, check_in_date, check_out_date, free,
	                     for_group)


def can_save_without_room(
	property: str,
	room_type: str,
	check_in_date: str,
	check_out_date: str,
) -> bool:
	"""True when saving a stay with no room number would be accepted: the type
	has something left to sell on every night, overbooking allowance included,
	and the villa <-> room lockout does not apply."""
	from kamra.kamra.doctype.reservation.reservation import villa_lockout_conflict

	left = unsold_by_night(
		property, room_type, _nights(check_in_date, check_out_date)
	)
	if not left or not min(left):
		return False
	return not villa_lockout_conflict(
		property, room_type, check_in_date, check_out_date
	)


def available_rooms_via_siu(
	property: str,
	room_type: str,
	check_in_date: str,
	check_out_date: str,
	exclude: str | list | None = None,
) -> list[dict]:
	"""Physical rooms behind free individual SIUs for this room type.

	Preserves the legacy ``available_rooms`` return shape so desk/public
	callers keep working during the migration.
	"""
	rows = availability(
		property,
		room_type=room_type,
		check_in_date=check_in_date,
		check_out_date=check_out_date,
		exclude=exclude,
	)
	rooms = []
	seen = set()
	for r in rows:
		if not r["sellable"] or r["unit_kind"] != "individual":
			continue
		for room in r.get("rooms") or []:
			if room["name"] in seen:
				continue
			seen.add(room["name"])
			# Match legacy SQL as_dict shape (attribute + key access).
			rooms.append(frappe._dict(room))
	return rooms


# ---------------------------------------------------------------------------
# Internals
# ---------------------------------------------------------------------------


def _assert_dates(check_in_date: str, check_out_date: str):
	if date_diff(check_out_date, check_in_date) < 0:
		frappe.throw(frappe._("Check-out cannot be before check-in."))


def _nights(check_in_date: str, check_out_date: str) -> list[str]:
	n = max(date_diff(check_out_date, check_in_date), 1)  # day-use = 1 night
	return [str(add_days(check_in_date, i)) for i in range(n)]


def _load_units(
	property: str,
	*,
	siu: str | None = None,
	room_type: str | None = None,
) -> list[dict]:
	filters: dict[str, Any] = {"property": property, "is_active": 1}
	if siu:
		filters["name"] = siu
	if room_type:
		filters["room_type"] = room_type
	units = frappe.get_all(
		"Sellable Unit",
		filters=filters,
		fields=[
			"name",
			"unit_name",
			"unit_kind",
			"room_type",
			"competition_group",
			"is_auto_assignable",
			"turnover_buffer_hours",
		],
		order_by="unit_name asc",
	)
	if not units:
		return []
	# Attach physical rooms
	room_rows = frappe.get_all(
		"Sellable Unit Room",
		filters={"parent": ("in", [u.name for u in units])},
		fields=["parent", "room"],
	)
	rooms_by_parent = defaultdict(list)
	room_names = [r.room for r in room_rows if r.room]
	room_meta = {}
	if room_names:
		for rm in frappe.get_all(
			"Room",
			filters={"name": ("in", room_names)},
			fields=["name", "room_number", "housekeeping_status"],
		):
			room_meta[rm.name] = rm
	for rr in room_rows:
		meta = room_meta.get(rr.room)
		if meta:
			rooms_by_parent[rr.parent].append(meta)
	for u in units:
		u["rooms"] = rooms_by_parent.get(u.name, [])
	return units


def _load_bookings(property: str, check_in_date: str, check_out_date: str,
                   exclude: str | None = None) -> list[dict]:
	# Prefer sellable_unit when present; fall back to room / room_type so
	# pre-migration reservations still block inventory.
	fields = [
		"name",
		"room",
		"room_type",
		"check_in_date",
		"check_out_date",
		"status",
	]
	if frappe.db.has_column("Reservation", "sellable_unit"):
		fields.append("sellable_unit")
	return frappe.get_all(
		"Reservation",
		filters={
			"property": property,
			"status": ("in", list(LIVE_STATUSES)),
			"check_in_date": ("<", check_out_date),
			"check_out_date": (">", check_in_date),
			**left_out(exclude),
		},
		fields=fields,
	)


def _load_room_blocks(
	property: str, check_in_date: str, check_out_date: str
) -> dict[str, list[dict]]:
	rows = frappe.get_all(
		"Room Block",
		filters={
			"property": property,
			"block_status": "Active",
			# a day-use stay takes its one day
			"from_date": ("<", max(getdate(check_out_date), getdate(add_days(check_in_date, 1)))),
			"to_date": (">", check_in_date),
		},
		fields=["name", "room", "from_date", "to_date", "reason"],
	)
	by_room: dict[str, list[dict]] = defaultdict(list)
	for r in rows:
		if r.room:
			by_room[r.room].append(r)
	return by_room


def _covers(booking: dict, night: str) -> bool:
	"""A stay occupies [check_in, check_out). Day-use occupies check_in night."""
	ci = getdate(booking["check_in_date"])
	co = getdate(booking["check_out_date"])
	d = getdate(night)
	if co <= ci:
		return d == ci
	return ci <= d < co


def _competition_state(
	units: list[dict], bookings: list[dict], nights: list[str]
) -> dict[str, dict[str, dict[str, int]]]:
	"""group → night → {individual_booked, whole_booked, individual_total}."""
	units_by_group: dict[str, list[dict]] = defaultdict(list)
	for u in units:
		units_by_group[u["competition_group"]].append(u)

	# Also need full group membership for competition math even if the caller
	# filtered to one room_type — load siblings by competition_group.
	groups = list(units_by_group.keys())
	if groups:
		siblings = frappe.get_all(
			"Sellable Unit",
			filters={
				"competition_group": ("in", groups),
				"is_active": 1,
			},
			fields=["name", "unit_kind", "competition_group", "room_type"],
		)
		for s in siblings:
			units_by_group[s.competition_group].append(s)

	# Deduplicate siblings
	for g, lst in list(units_by_group.items()):
		seen = set()
		deduped = []
		for u in lst:
			if u["name"] in seen:
				continue
			seen.add(u["name"])
			deduped.append(u)
		units_by_group[g] = deduped

	siu_names = {u["name"] for lst in units_by_group.values() for u in lst}
	bookings_by_siu = defaultdict(list)
	for b in bookings:
		su = b.get("sellable_unit")
		if su and su in siu_names:
			bookings_by_siu[su].append(b)

	# Room → SIU map for pre-migration reservations that only set `room`.
	room_to_siu = {}
	room_links = frappe.get_all(
		"Sellable Unit Room",
		filters={"parent": ("in", list(siu_names))} if siu_names else {"parent": ""},
		fields=["parent", "room"],
	)
	# A room can be listed by more than one unit: its own individual unit, a composite and a whole_property
	# unit that uses it. A stay that only names its room belongs to the individual unit first, then to a
	# composite; a whole_property unit that merely contains the room comes last. Without this order the
	# answer depended on which link the database happened to return last.
	kind_of = {u["name"]: u["unit_kind"] for lst in units_by_group.values() for u in lst}
	rank = {"individual": 0, "composite": 1}
	for link in sorted(room_links, key=lambda x: rank.get(kind_of.get(x.parent), 2)):
		if link.room and link.room not in room_to_siu:
			room_to_siu[link.room] = link.parent

	for b in bookings:
		if b.get("sellable_unit"):
			continue
		# Assigned room → individual / composite SIU.
		if b.get("room") and b["room"] in room_to_siu:
			bookings_by_siu[room_to_siu[b["room"]]].append(b)
			continue
		# Unassigned Villa-category stay → whole_property SIU of that type.
		rt = b.get("room_type")
		if not rt:
			continue
		category = frappe.db.get_value("Room Type", rt, "room_category")
		if category == "Villa":
			# the FIRST matching whole-property unit, across all groups - a
			# bare `break` only left the inner loop, so one stay was counted
			# against a unit in every group
			unit = next(
				(u for lst in units_by_group.values() for u in lst
				 if u["unit_kind"] == "whole_property" and u["room_type"] == rt),
				None)
			if unit:
				bookings_by_siu[unit["name"]].append(b)

	state: dict[str, dict[str, dict[str, int]]] = {}
	for g, lst in units_by_group.items():
		individuals = [u for u in lst if u["unit_kind"] == "individual"]
		wholes = [u for u in lst if u["unit_kind"] == "whole_property"]
		state[g] = {}
		for night in nights:
			i_booked = 0
			for u in individuals:
				if any(_covers(b, night) for b in bookings_by_siu.get(u["name"], [])):
					i_booked += 1
			w_booked = 0
			for u in wholes:
				if any(_covers(b, night) for b in bookings_by_siu.get(u["name"], [])):
					w_booked = 1
					break
			state[g][night] = {
				"individual_booked": i_booked,
				"whole_booked": w_booked,
				"individual_total": len(individuals),
			}
	return state


def _villa_lockout_state(bookings: list[dict], nights: list[str]) -> dict:
	"""night -> {"villa": reservation or None, "rooms": reservation or None}:
	the live whole-villa / member-room booking covering that night. Uses
	is_entire_place, the test the write-time villa lockout uses."""
	from kamra.kamra.doctype.reservation.reservation import is_entire_place
	state = {n: {"villa": None, "rooms": None} for n in nights}
	for b in bookings:
		side = "villa" if is_entire_place(b.get("room_type")) else "rooms"
		for n in nights:
			if state[n][side] is None and _covers(b, n):
				state[n][side] = b["name"]
	return state


def _unit_availability(
	unit: dict,
	nights: list[str],
	*,
	by_room: dict,
	by_room_type: dict,
	blocks: dict,
	group_state: dict,
	include_reasons: bool,
	villa_lock: dict | None = None,
) -> dict:
	from kamra.kamra.doctype.reservation.reservation import is_entire_place
	sellable_per_night = []
	blocked: list[dict] = []
	rooms = unit.get("rooms") or []
	# a whole-villa unit is locked out by a booked member room, and the
	# other way round
	lock_side = "rooms" if is_entire_place(unit.get("room_type")) else "villa"

	for night in nights:
		reasons = []
		free = 1

		# Room-level reservation / block for individual & composite units.
		if unit["unit_kind"] in ("individual", "composite"):
			if not rooms:
				free = 0
				reasons.append(
					{"date": night, "reason": "no_physical_room", "reference": unit["name"]}
				)
			else:
				for rm in rooms:
					if rm.housekeeping_status == "Out of Order":
						free = 0
						reasons.append(
							{
								"date": night,
								"reason": "out_of_order",
								"reference": rm.name,
							}
						)
					for b in by_room.get(rm.name, []):
						if _covers(b, night):
							free = 0
							reasons.append(
								{
									"date": night,
									"reason": "reservation",
									"reference": b["name"],
								}
							)
					for blk in blocks.get(rm.name, []):
						bf, bt = getdate(blk.from_date), getdate(blk.to_date)
						d = getdate(night)
						if bf <= d < bt:
							free = 0
							reasons.append(
								{
									"date": night,
									"reason": "owner_block"
									if (blk.reason or "").lower().startswith("owner")
									else "room_block",
									"reference": blk.name,
								}
							)

		# Competition group (ADR-004).
		gs = group_state.get(unit["competition_group"], {}).get(night)
		if gs:
			if unit["unit_kind"] == "whole_property":
				if gs["whole_booked"] or gs["individual_booked"] > 0:
					free = 0
					reasons.append(
						{
							"date": night,
							"reason": "competition",
							"reference": unit["competition_group"],
						}
					)
			elif unit["unit_kind"] == "individual":
				if gs["whole_booked"]:
					free = 0
					reasons.append(
						{
							"date": night,
							"reason": "competition",
							"reference": unit["competition_group"],
						}
					)

		lock = (villa_lock or {}).get(night, {}).get(lock_side)
		if lock:
			free = 0
			reasons.append(
				{"date": night, "reason": "villa_lockout", "reference": lock}
			)

		sellable_per_night.append(free)
		if include_reasons:
			blocked.extend(reasons)

	sellable = 1 if sellable_per_night and all(sellable_per_night) else 0
	result = {
		"siu": unit["name"],
		"unit_name": unit["unit_name"],
		"unit_kind": unit["unit_kind"],
		"room_type": unit["room_type"],
		"competition_group": unit["competition_group"],
		"sellable": sellable,
		"sellable_per_night": sellable_per_night,
		"rooms": [
			{
				"name": r.name,
				"room_number": r.room_number,
				"housekeeping_status": r.housekeeping_status,
			}
			for r in rooms
		],
	}
	if include_reasons:
		result["blocked"] = blocked
	return result
