"""Everyone sleeping in the house on a day, one by one ("Total guests staying" on In House). The kitchen counts its
breakfasts with it, so the lines always add up to the people of the stays "In house" lists: whoever is not on the
register yet has a line without a name."""

# No `from __future__ import annotations` here: with it Frappe does not check that `property` is a text, and a list
# ("!=", …) would read the people of every hotel.
import frappe
from frappe.utils import add_days, cint, get_datetime, getdate, now_datetime, nowdate

from kamra.authz import require_perm
from kamra.reads import reads_only

KINDS = ("adult", "child", "infant")


@frappe.whitelist()
@require_perm("Property", "view_snapshot")
@reads_only
def people_in_house(property: str | None = None, date: str | None = None) -> dict:
	"""Who stays at the hotel on a day (today by default), a line per person, by room and the main guest first: `people`,
	and how many are `adults`, `children` and `infants`. The stays are the ones front_desk_snapshot gives as `in_house`.
	No ID or phone. Not an agent tool."""
	from kamra.api import _in_house_on, _property_scope
	from kamra.business_date import hotel_today
	scope = property or _property_scope()
	today = hotel_today(scope if isinstance(scope, str) else None, nowdate())
	date = str(getdate(date or today))
	stays = _in_house_on(scope, date, today, [
		"name", "guest_name", "check_in_date", "check_out_date", "actual_check_in", "adults", "children", "infants",
		"over_capacity_guests", "room.room_number as room_number", "room_type.room_type_name as room_type_name",
		"room_type.adults_capacity as adults_capacity", "room_type.children_capacity as children_capacity",
		"room_type.max_total_occupants as max_total_occupants", "room_type.free_child_age as free_child_age",
		"room_type.child_age_limit as child_age_limit"])
	register = {}
	for o in frappe.get_all(
			"Stay Occupant", filters={"parenttype": "Reservation", "parent": ("in", [r.name for r in stays] or [""])},
			fields=["parent", "full_name", "age", "guest_stated_age", "arrived_at", "left_at"], order_by="idx asc"):
		register.setdefault(o.parent, []).append(o)
	# today, who is here now; another day, who was or will be here when it ends
	at = now_datetime() if date == today else get_datetime(add_days(date, 1))
	stays.sort(key=lambda r: (not r.room_number, str(r.room_number or "").zfill(12), r.name))
	people = [line for r in stays for line in _people_of(r, register.get(r.name, []), at)]
	count = {k: sum(p["kind"] == k for p in people) for k in KINDS}
	return {"date": date, "adults": count["adult"], "children": count["child"], "infants": count["infant"],
	        "people": people}


def _party(r) -> dict:
	"""How many of each the stay is for. Guests by arrangement come on top, unless the booking counts them already among
	its adults or children (pricing.capacity_overflow)."""
	from kamra.pricing import capacity_overflow
	infants = max(0, min(cint(r.infants), cint(r.children)))
	adults, children = max(1, cint(r.adults)), max(0, cint(r.children) - infants)
	extra = cint(r.over_capacity_guests)
	if extra > 0:
		adults += max(0, extra - capacity_overflow(r, adults, children)[0])
	return {"adult": adults, "child": children, "infant": infants}


def _away(o, r, at) -> bool:
	"""Left already, or joins the stay later (who came with the guest arrived at the check-in, whatever its hour)."""
	if o.left_at and get_datetime(o.left_at) <= at:
		return True
	came = get_datetime(o.arrived_at) if o.arrived_at else None
	return bool(came and came > at and not (r.actual_check_in and came <= get_datetime(r.actual_check_in)))


def _people_of(r, register, at) -> list[dict]:
	from kamra.pricing import party_by_age
	left = _party(r)  # places of the party nobody has taken yet
	size = sum(left.values())
	named = list(register)
	if 1 + len(named) > size:  # the main guest, written on the register too, is one person
		main = (r.guest_name or "").strip().casefold()
		again = next((o for o in named if (o.full_name or "").strip().casefold() == main), None)
		if again:
			named.remove(again)

	def line(name, kind, age=None, main=False):
		return {"reservation": r.name, "name": name, "main": main, "guest_name": r.guest_name, "kind": kind,
		        "age": age if kind == "child" else None, "room_number": r.room_number,
		        "room_type_name": r.room_type_name, "check_out_date": str(r.check_out_date)}

	def free_place() -> str:
		return next((k for k in KINDS if left[k] > 0), "adult")

	kinds = {}
	left["adult"] -= 1
	# an age says what they are, by the room type's own bands; the rest take the places that remain
	for o in sorted(named, key=lambda o: not (o.age or o.guest_stated_age)):
		age = o.age or o.guest_stated_age
		kinds[id(o)] = kind = KINDS[party_by_age(r, 0, [age]).index(1)] if age else free_place()
		left[kind] -= 1
	out = [line(r.guest_name, "adult", main=True)]
	out += [line((o.full_name or "").strip() or None, kinds[id(o)], o.age or o.guest_stated_age or None)
	        for o in named if not _away(o, r, at)]
	for _i in range(size - 1 - len(named)):
		kind = free_place()
		left[kind] -= 1
		out.append(line(None, kind))
	return out
