"""What a Season does to the prices, before and after it is saved.

The Seasons form asks here what a change is about to do ("8 January, Double:
190 -> 228"), and the Season itself asks here whether it may be saved. The
prices come from kamra.pricing, the same stack the quote, the calendar and the
channel manager read: nothing on the screen works a price out."""

from __future__ import annotations

from decimal import Decimal

import frappe
from frappe import _
from frappe.utils import add_days, add_months, cint, date_diff, flt, formatdate, getdate, nowdate

from kamra.authz import assert_property_access, require_perm
from kamra.pricing import (SEASON_FIELDS, days_cover, occupancy_rate, rail_for_day,
                           season_stack, season_stack_rate, seasons_between)

WEEK = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
EXAMPLES = 4  # nights shown for each room type


def normal_days(days) -> str:
	"""A day list as Kamra reads it ("fri, sat"); blank when it is every day.
	A day nobody can read is refused: it would never cover a night."""
	asked = [d.strip().lower() for d in str(days or "").split(",") if d.strip()]
	names = {"weekend", "weekends", "weekday", "weekdays", *WEEK, "monday", "tuesday", "tues",
	         "wednesday", "thur", "thurs", "thursday", "friday", "saturday", "sunday"}
	for d in asked:
		if d not in names:
			frappe.throw(_("{0} is not a day of the week.").format(d))
	covered = [d for d in WEEK if asked and days_cover(",".join(asked), d)]
	return "" if len(covered) == len(WEEK) else ", ".join(covered)


def priced_by_person(rt) -> bool:
	"""A room type where guests above the base occupancy pay an extra."""
	return (cint(rt.adults_capacity) > (cint(rt.base_occupancy) or 2)
	        and flt(rt.extra_adult_price) > 0)


def season_room_types(property: str, room_type: str | None) -> list:
	"""The room types a season moves: its own, or every active one."""
	names = [room_type] if room_type else frappe.get_all(
		"Room Type", filters={"property": property, "disabled": 0},
		pluck="name", order_by="base_price asc, name asc")
	return [frappe.get_cached_doc("Room Type", n) for n in names]


def _row(doc) -> frappe._dict:
	"""A season as seasons_between gives it, from a document."""
	row = frappe._dict({f: doc.get(f) for f in SEASON_FIELDS})
	# one not saved yet is the last one made
	row.creation = str(doc.get("creation") or "9999")
	row.name = doc.get("name") or "(new)"
	return row


def free_priority(doc) -> int:
	"""The priority that puts this season over the ones it overlaps."""
	over = [s for s in seasons_between(doc.property, doc.start_date, doc.end_date)
	        if s.name != doc.get("name") and (s.room_type or "") == (doc.get("room_type") or "")]
	return max((cint(s.priority) for s in over), default=-1) + 1


def extra_person_in_force(property: str, room_type: str, date) -> dict:
	"""The Season fields that keep what the extra person pays on `date`, for a
	fixed price on a room type that charges by person; {} on any other."""
	rt = frappe.get_cached_doc("Room Type", room_type)
	if not priced_by_person(rt):
		return {}
	stack = season_stack(seasons_between(property, date, date), date, room_type)
	base = stack[-1] if stack and stack[-1].priced_by_occupancy else rt
	return {"priced_by_occupancy": 1, "extra_adult_price": flt(base.extra_adult_price),
	        "child_price": flt(base.child_price)}


def season_effect(doc) -> list[dict]:
	"""What saving `doc` (a Season, saved or not) does from today on: for each
	room type, every night it covers or covered, with the price of each party
	size before and after, and the season that leaves it without effect.

	[{"rt": Room Type, "nights": [{"date", "covered", "acts", "over", "before",
	"after"}]}]; before and after are {adults: Decimal}."""
	saved = frappe.db.get_value("Season", doc.name, ["start_date", "end_date", "room_type"],
	                            as_dict=True) if doc.get("name") else None
	starts = [getdate(x.start_date) for x in (doc, saved) if x]
	ends = [getdate(x.end_date) for x in (doc, saved) if x]
	start, end = max(min(starts), getdate(nowdate())), max(ends)
	if end < start:
		return []
	now = seasons_between(doc.property, start, end)
	mine = _row(doc)
	then = [s for s in now if s.name != mine.name] + ([] if cint(doc.get("disabled")) else [mine])
	room_types = season_room_types(doc.property, doc.get("room_type"))
	if saved and doc.get("room_type") and saved.room_type != doc.room_type:
		# moved from another room type (or from all of them): those change too
		have = {rt.name for rt in room_types}
		room_types += [rt for rt in season_room_types(doc.property, saved.room_type)
		               if rt.name not in have]
	out = []
	for rt in room_types:
		mine_now = [s for s in now if not s.room_type or s.room_type == rt.name]
		mine_then = [s for s in then if not s.room_type or s.room_type == rt.name]
		parties = range(1, max(cint(rt.adults_capacity), cint(rt.base_occupancy), 1) + 1)
		known: dict = {}

		def prices(stack, day, rt=rt, parties=parties, known=known):
			# a night's price hangs on its stack and (small groups) its weekday
			key = (tuple((s.name, s is mine) for s in stack), day.weekday())
			if key not in known:
				known[key] = {n: season_stack_rate(
					stack, day, occupancy_rate(rt, n, 0, day), rt, adults=n, children=0)
					for n in parties}
			return known[key]

		nights = []
		for i in range(date_diff(end, start) + 1):
			day = getdate(add_days(start, i))
			was, will = season_stack(mine_now, day, rt.name), season_stack(mine_then, day, rt.name)
			covered = (mine in mine_then and getdate(mine.start_date) <= day <= getdate(mine.end_date)
			           and days_cover(mine.days_of_week, day.strftime("%a").lower()))
			if not covered and not any(s.name == mine.name for s in was):
				continue
			acts = any(s is mine for s in will)
			nights.append({"date": day, "covered": covered, "acts": acts,
			               "over": will[-1] if covered and not acts else None,
			               "before": prices(was, day), "after": prices(will, day)})
		out.append({"rt": rt, "nights": nights})
	return out


def _money(property: str, value) -> str:
	from kamra.localization import money_text
	return money_text(property, value)


def check_season_prices(doc) -> None:
	"""Refuse a season that leaves a night at 0 or less, or that takes a price
	outside the property's Rate Guardrails. Only the nights it acts on count."""
	rails = frappe.get_all(
		"Rate Guardrail", filters={"property": doc.property, "disabled": 0},
		fields=["name", "room_type", "floor_price", "ceiling_price", "days_of_week"])
	for room in season_effect(doc):
		rt = room["rt"]
		own = [g for g in rails if not g.room_type or g.room_type == rt.name]
		seen = set()
		for night in room["nights"]:
			key = (id(night["before"]), id(night["after"]), night["date"].weekday())
			if not night["acts"] or key in seen:
				continue
			seen.add(key)
			low, high = min(night["after"].values()), max(night["after"].values())
			where = (rt.room_type_name, formatdate(night["date"]))
			if low <= 0:
				frappe.throw(_("{0} would be sold at {1} on {2}. Check the value: a night cannot cost 0 or less.").format(
					where[0], _money(doc.property, low), where[1]), title=_("Night without a price"))
			rail = rail_for_day(own, rt.name, night["date"].strftime("%a").lower())
			if not rail or night["before"] == night["after"]:
				continue
			if flt(rail.floor_price) and low < Decimal(str(rail.floor_price)):
				frappe.throw(_("{0} would cost {1} on {2}, below the lowest price in Rate guardrails ({3}).").format(
					where[0], _money(doc.property, low), where[1], _money(doc.property, rail.floor_price)),
					title=_("Rate guardrails"))
			if flt(rail.ceiling_price) and high > Decimal(str(rail.ceiling_price)):
				frappe.throw(_("{0} would cost {1} on {2}, above the highest price in Rate guardrails ({3}).").format(
					where[0], _money(doc.property, high), where[1], _money(doc.property, rail.ceiling_price)),
					title=_("Rate guardrails"))


def _party_prices(night: dict) -> list[dict]:
	"""The night's prices with the party sizes that pay the same put together,
	named by the largest: a double is one line, a triple "2" and "3"."""
	out: list[dict] = []
	for n in sorted(night["after"]):
		row = {"adults": n, "before": float(night["before"][n]), "after": float(night["after"][n])}
		if out and (out[-1]["before"], out[-1]["after"]) == (row["before"], row["after"]):
			out[-1] = row
		else:
			out.append(row)
	return out


def _covered_by(nights: list) -> list[dict]:
	"""The seasons that leave this one without effect, each with its dates."""
	out: list[dict] = []
	for night in nights:
		s = night["over"]
		if not s:
			continue
		found = next((x for x in out if x["name"] == s.name), None)
		if not found:
			found = {"name": s.name, "season": s.season_name, "from": str(night["date"]), "nights": 0}
			out.append(found)
		found["to"] = str(night["date"])
		found["nights"] += 1
	return out


@frappe.whitelist()
@require_perm("Rate Plan", "view_rates")
def season_preview(property: str, season: dict | str) -> dict:
	"""What saving this season would do, without saving it: for each room type
	the nights whose price changes, a few of them with the price before and
	after for each party size, and the seasons that cover it. `problem` is the
	reason it cannot be saved yet."""
	assert_property_access(property)
	values = frappe.parse_json(season) or {}
	name = values.get("name")
	if name:
		doc = frappe.get_doc("Season", name)
		if doc.property != property:
			frappe.throw(_("That season is at another property."))
	else:
		doc = frappe.new_doc("Season")
	fields = {f.fieldname for f in doc.meta.fields}
	doc.update({k: v for k, v in values.items() if k in fields and k != "property"})
	doc.property = property
	if not doc.get("start_date") or not doc.get("end_date"):
		return {"problem": None, "rooms": [], "priority": None}
	doc._fix_numeric_types()
	problem = None
	before = len(frappe.local.message_log or [])
	try:
		doc.check()
	except frappe.ValidationError as e:
		problem = str(e)
		# the form shows `problem`; it is not an error of this call
		del frappe.local.message_log[before:]
	rooms = []
	if getdate(doc.start_date) <= getdate(doc.end_date) and doc.get("adjustment_value") not in (None, ""):
		for room in season_effect(doc):
			changed = [n for n in room["nights"] if n["before"] != n["after"]]
			examples, kinds = [], {}
			for n in changed:
				key = str(_party_prices(n))
				if key in kinds:
					kinds[key]["nights"] += 1
				elif len(examples) < EXAMPLES:
					kinds[key] = {"date": str(n["date"]), "nights": 1, "prices": _party_prices(n)}
					examples.append(kinds[key])
			rooms.append({"room_type": room["rt"].name, "name": room["rt"].room_type_name,
			              "covered": sum(1 for n in room["nights"] if n["covered"]),
			              "acts": sum(1 for n in room["nights"] if n["acts"]),
			              "changed": len(changed), "examples": examples,
			              "covered_by": _covered_by(room["nights"])})
	return {"problem": problem, "rooms": rooms, "priority": cint(doc.priority)}


MONTHS_AHEAD = 24  # how far a guest may be booking


def nights_without_season(property: str, start, end) -> list[dict]:
	"""The runs of nights in [start, end] some room type sells at its base price
	because no season covers them: [{"from", "to", "nights"}]."""
	seasons = seasons_between(property, start, end)
	room_types = season_room_types(property, None)
	out: list[dict] = []
	for i in range(date_diff(end, start) + 1):
		day = getdate(add_days(start, i))
		if all(season_stack(seasons, day, rt.name) for rt in room_types):
			continue
		if out and date_diff(day, out[-1]["to"]) == 1:
			out[-1]["to"] = day
			out[-1]["nights"] += 1
		else:
			out.append({"from": day, "to": day, "nights": 1})
	return out


def warn_missing_seasons() -> None:
	"""Once a week: tell the bell when nights already on sale have no season, so
	they are sold at the base price. It never closes a date."""
	from kamra.notifications import _day, record
	start = getdate(nowdate())
	end = getdate(add_months(start, MONTHS_AHEAD))
	for property in frappe.get_all("Season", filters={"disabled": 0}, pluck="property", distinct=True):
		gaps = nights_without_season(property, start, end)
		if not gaps:
			continue
		first, nights = gaps[0], sum(g["nights"] for g in gaps)
		record(property, "revenue", lambda first=first, nights=nights: _(
			"Seasons missing from {0} to {1}: those nights are sold at the base price ({2} nights in the next {3} months)"
			).format(_day(first["from"]), _day(first["to"]), nights, MONTHS_AHEAD), route="/seasons")
