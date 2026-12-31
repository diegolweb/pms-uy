"""Kamra's pricing engine.

Deterministic by design: agents and humans both get quotes from this module;
no LLM ever computes money. Resolution order per night:
  season-adjusted occupancy rate -> long-stay discount (guardrail floor)
  -> rate-plan modifier -> meal plan -> voucher discount -> tax.
"""

from contextlib import contextmanager
from decimal import Decimal

import frappe
from frappe import _
from frappe.utils import add_days, cint, date_diff, formatdate, getdate, nowdate

from kamra.localization import default_currency, pack_for
from kamra.reads import once
from kamra.reservation_state import LIVE_STATUSES


def _dec(v) -> Decimal:
	return Decimal(str(v or 0))


def pet_charge_amount(prop, pets: int, nights: int) -> Decimal:
	"""What the property charges for this many pets over the stay, before
	tax. Per stay by default - most homestays charge once per pet, not per
	night - with Per night for the ones that price it like a room."""
	pets = max(0, cint(pets))
	if not pets:
		return Decimal(0)
	if not cint(prop.get("pets_allowed")):
		frappe.throw(_("This property does not accept pets."))
	amount = _dec(prop.get("pet_charge")) * pets
	if (prop.get("pet_charge_basis") or "Per stay") == "Per night":
		amount *= max(cint(nights), 1)
	return amount


def small_group_allows_stay(rt, check_in, check_out) -> bool:
	"""Does the small-group rate survive this particular stay?

	Properties that price small parties per head usually mean it midweek
	only, and treat a stay that touches a weekend as a weekend stay
	throughout - you cannot have two nights of a villa at the per-head rate
	because the first one happened to be a Thursday. `small_group_whole_stay`
	says so: every night has to fall on a small-group day, or the rate is off
	for the whole booking.

	Off (the default), each night is judged on its own, which is what a
	property wanting a simple midweek discount expects.
	"""
	if not rt.get("small_group_whole_stay"):
		return True
	days = rt.get("small_group_days")
	if not days:
		return True
	nights = max(1, int(date_diff(check_out, check_in) or 0))
	return all(
		days_cover(days, getdate(add_days(check_in, i)).strftime("%a").lower())
		for i in range(nights)
	)


def _small_group_rate(rt, adults: int, date=None) -> Decimal | None:
	"""Per-person rate for a party smaller than the room type's small-group
	threshold, or None when the rule does not apply.

	Whole-place lets (villas, homestays) often price a small midweek party
	per head rather than charging the full house rate - "under 5 guests, 4,000
	each". Kamra's standard model only ever ADDS for guests beyond base
	occupancy, so without this a party of three pays the eight-person rate.

	`small_group_days` scopes the rule to the days it applies on (blank = every
	day), which is what keeps a midweek-only rule from undercutting the weekend
	house rate. With no date in hand the rule is treated as day-agnostic.
	"""
	threshold = int(rt.get("small_group_max_adults") or 0)
	per_adult = _dec(rt.get("small_group_price_per_adult"))
	if not threshold or not per_adult or adults >= threshold:
		return None
	if date is not None and not days_cover(
			rt.get("small_group_days"), getdate(date).strftime("%a").lower()):
		return None
	return adults * per_adult


def _extra_adult_charge(rt, adults: int) -> Decimal:
	"""What guests beyond the base occupancy add, up to the room's capacity.

	The rate card only covers the room as sold - base occupancy plus the
	extra adults it can take. Anyone beyond the stated capacity is there by
	arrangement, on a mattress on the floor, and what they cost is agreed
	with the guest rather than read off a rate card. That amount lives on the
	booking (`over_capacity_charge`), so the engine stops at capacity and does
	not invent a price for people it was never asked about.
	"""
	base = int(rt.base_occupancy or 2)
	cap = int(rt.get("adults_capacity") or 0)
	billable = min(adults, cap) if cap else adults
	extra = max(0, billable - base)
	return extra * _dec(rt.extra_adult_price)


def occupancy_rate(rt, adults: int, children: int, date=None,
                   allow_small_group: bool = True) -> Decimal:
	"""Nightly room rate for a party, from Room Type occupancy pricing.

	`date` is optional and only used by the small-group rule, so every existing
	caller keeps its behaviour; pass the night being priced to honour
	`small_group_days`. `allow_small_group=False` switches that rate off for
	the whole stay - see small_group_allows_stay().
	"""
	adults = max(1, int(adults or 1))
	children = int(children or 0)

	# Where children fill the base occupancy alongside adults, they also
	# decide whether the party is a small group: four adults and two children
	# are six guests, not a party of four with two extras.
	counts_children = bool(rt.get("children_within_base_occupancy"))
	guests = adults + children if counts_children else adults
	small = _small_group_rate(rt, guests, date) if allow_small_group else None
	if small is not None and counts_children:
		return small  # every guest, child or adult, is in the per-head price
	if small is not None:
		rate = small
	elif adults == 1 and rt.single_occupancy_price:
		rate = _dec(rt.single_occupancy_price)
	else:
		rate = _dec(rt.base_price)
		rate += _extra_adult_charge(rt, adults)

	# children between free_child_age and child_age_limit pay child_price;
	# the API treats older children as adults upstream.
	rate += _child_charge(rt, adults, children, priced_per_head=small is not None)
	return rate


def _child_charge(rt, adults: int, children: int,
                  priced_per_head: bool = False) -> Decimal:
	"""What the children in a party add to the nightly rate.

	By default every child is charged, which suits a room sold per person.
	A whole-place let is different: the rate buys the house up to its base
	occupancy, so a family of six adults and two children in a house that
	sleeps eight has already paid for all eight - charging the children again
	bills the same beds twice. `children_within_base_occupancy` switches to
	that reading, where children fill the base occupancy alongside adults and
	only the guests beyond it are charged.

	A small-group rate is already per head, so every child is charged there
	whichever way the flag is set.
	"""
	per_child = _dec(rt.child_price)
	if not children or not per_child:
		return Decimal(0)
	if priced_per_head or not rt.get("children_within_base_occupancy"):
		return children * per_child
	base = int(rt.base_occupancy or 2)
	# adults take the base occupancy first; children fill what is left
	free_seats = max(0, base - adults)
	return max(0, children - free_seats) * per_child


def free_child_age(rt) -> int:
	"""Up to this age a child is an infant: free, and takes no bed."""
	age = (rt or {}).get("free_child_age")
	return 5 if age is None else int(age)


def party_by_age(rt, adults: int, child_ages) -> tuple[int, int, int]:
	"""Split a party's children by the room type's age bands.

	Returns (adults, children, infants). A child at or under `free_child_age`
	is an infant: free, and not counted toward the price tier or the room's
	capacity. Above `child_age_limit` a child is charged as an adult.
	"""
	free_age = free_child_age(rt)
	limit = rt.get("child_age_limit")
	limit = 11 if limit is None else int(limit)
	ages = [int(a) for a in (child_ages or []) if str(a).strip() != ""]
	infants = sum(1 for a in ages if a <= free_age)
	older = sum(1 for a in ages if a > limit)
	return (int(adults or 0) + older, len(ages) - infants - older, infants)


def capacity_overflow(cap, adults: int, children: int,
                      extra_guests: int = 0) -> tuple[int, int]:
	"""(guests above what the room sleeps, extra guests it may take).

	Guests above capacity arrive either as extra guests on top of a full room
	or, from older bookings and API callers, counted inside adults or
	children - never both, so the two are not added.

	`max_total_occupants` (when set) caps adults + children together, so a
	room that sleeps 6 adults or 6 children still refuses 6 + 1 (#342).
	"""
	cap_a = int(cap.get("adults_capacity") or 0)
	cap_c = int(cap.get("children_capacity") or 0)
	overflow = ((max(0, int(adults or 0) - cap_a) if cap_a else 0)
	            + (max(0, int(children or 0) - cap_c) if cap_c else 0))
	max_total = int(cap.get("max_total_occupants") or 0)
	if max_total:
		total = int(adults or 0) + int(children or 0)
		overflow = max(overflow, max(0, total - max_total))
	return max(int(extra_guests or 0), overflow), int(cap.get("max_extra_beds") or 0)


def forecast_occupancy(property: str, date,
                       exclude: str | None = None) -> float:
	"""Property occupancy for a future date: live reservations covering that
	night over sellable rooms. This is the demand signal hurdle tiers key on.

	`exclude` leaves one reservation out - re-quoting a saved booking must
	not count the booking itself, or an amendment would price against a
	house the original booking never saw."""
	total = frappe.db.count("Room", {"property": property})
	if not total:
		return 0.0
	sold = frappe.db.sql(
		"""SELECT COUNT(*) FROM `tabReservation`
		   WHERE property = %(p)s AND status IN %(live)s
		     AND name != %(x)s
		     AND check_in_date <= %(d)s
		     AND GREATEST(check_out_date,
		                  DATE_ADD(check_in_date, INTERVAL 1 DAY)) > %(d)s""",
		{"p": property, "d": str(date), "x": exclude or "", "live": LIVE_STATUSES})[0][0]
	return round(sold / total * 100, 1)


def demand_tier(property: str, room_type: str, date,
                occupancy: float | None = None) -> dict | None:
	"""The active hurdle tier for a date: the highest occupancy threshold the
	forecast has crossed (room-type-specific rows beat property-wide ones).
	Returns {occupancy, occupancy_from, premium_pct, min_rate} or None."""
	occ = forecast_occupancy(property, date) if occupancy is None else occupancy
	rows = frappe.get_all(
		"Hurdle Rate",
		filters={"property": property, "disabled": 0,
		         "occupancy_from": ("<=", occ),
		         "room_type": ("in", [room_type, "", None])},
		fields=["room_type", "occupancy_from", "premium_pct", "min_rate"],
		order_by="occupancy_from desc")
	if not rows:
		return None
	specific = [r for r in rows if r.room_type == room_type]
	t = specific[0] if specific else rows[0]
	return {"occupancy": occ, "occupancy_from": float(t.occupancy_from),
	        "premium_pct": float(t.premium_pct or 0),
	        "min_rate": float(t.min_rate or 0)}


def demand_adjust(property: str, room_type: str, date, rate: Decimal,
                  occupancy: float | None = None) -> tuple[Decimal, dict | None]:
	"""Apply the active demand tier: premium % on top of the season rate,
	then the hurdle floor - the rate never sells below the tier's minimum."""
	tier = demand_tier(property, room_type, date, occupancy)
	if not tier:
		return rate, None
	rate = rate * (Decimal(1) + _dec(tier["premium_pct"]) / Decimal(100))
	if tier["min_rate"] and rate < _dec(tier["min_rate"]):
		rate = _dec(tier["min_rate"])
	return rate, tier


def days_cover(days_of_week: str | None, day_abbr: str) -> bool:
	"""Does a comma-separated day list cover this weekday?

	A blank list runs every day; otherwise the weekday has to be listed, with
	the weekend/weekday shorthands expanded. Shared by seasons, rate
	guardrails and small-group pricing so all three read a day list the same
	way - note that "weekend" means Sat+Sun, so a property whose weekend is
	Fri+Sat spells the days out.
	"""
	if not days_of_week:
		return True
	normalized_days = set()
	for d in (x.strip().lower() for x in str(days_of_week).split(",")):
		if d in ("weekend", "weekends"):
			normalized_days.update(["sat", "sun"])
		elif d in ("weekday", "weekdays"):
			normalized_days.update(["mon", "tue", "wed", "thu", "fri"])
		else:
			normalized_days.add(d[:3])
	return day_abbr in normalized_days


def rail_for_day(guardrails, room_type: str | None, day_abbr: str):
	"""The rate guardrail that governs this weekday, or None. The most
	specific rail wins: room-type + days, then room-type, then
	property-wide + days, then property-wide."""
	ranked = [((1 if g.room_type == room_type else 0,
	            1 if g.days_of_week else 0), g)
	          for g in guardrails if days_cover(g.days_of_week, day_abbr)]
	return max(ranked, key=lambda x: x[0])[1] if ranked else None


def long_stay_rule(property: str, room_type: str, nights: int):
	"""The Long Stay Discount a stay of `nights` earns, or None.

	The highest tier the stay reaches wins (7+ nights 10% and 28+ nights
	25%: a 30-night stay gets 25%); at the same tier a room-type rule beats
	a house-wide one."""
	if nights < 1:
		return None
	rules = frappe.get_all(
		"Long Stay Discount",
		filters={"property": property, "disabled": 0,
		         "min_nights": ("<=", nights),
		         "room_type": ("in", [room_type, "", None])},
		fields=["name", "min_nights", "discount_percent", "room_type"])
	if not rules:
		return None
	return max(rules, key=lambda r: (int(r.min_nights or 0),
	                                 1 if r.room_type else 0))


SEASON_FIELDS = ["name", "season_name", "adjustment_type", "adjustment_value",
                 "priced_by_occupancy", "extra_adult_price", "child_price",
                 "days_of_week", "room_type", "priority", "start_date", "end_date", "creation"]


def seasons_between(property: str, date_from, date_to) -> list:
	"""Every active season of the property touching [date_from, date_to]."""
	return frappe.get_all(
		"Season",
		filters={"property": property, "disabled": 0,
		         "start_date": ("<=", date_to), "end_date": (">=", date_from)},
		fields=SEASON_FIELDS)


def season_stack(seasons: list, date, room_type: str | None = None) -> list:
	"""The seasons that price `date` for this room type, from the one on top
	down to the one that sets the night.

	A season that names a room type moves only that room type's rate; one
	with the field left blank is house-wide - "blank = all", as the Seasons
	form says. The room-type season goes over a house-wide one and priority
	orders each group (the last one made on top when it ties), the same
	most-specific-wins rule the rate guardrails use. Without a room_type only
	house-wide seasons apply, so one room type's rate can never be charged
	for another.

	A Percent or an Amount moves the price under it, so the stack goes on
	down to the first Absolute, which sets the night whatever lies beneath."""
	day = getdate(date)
	abbr = day.strftime("%a").lower()
	todays = [s for s in seasons
	          if (not s.room_type or s.room_type == room_type)
	          and getdate(s.start_date) <= day <= getdate(s.end_date)
	          and days_cover(s.days_of_week, abbr)]
	todays.sort(key=lambda s: (1 if s.room_type else 0, cint(s.priority), str(s.creation or "")),
	            reverse=True)
	for i, s in enumerate(todays):
		if s.adjustment_type not in ("Percent", "Amount"):
			return todays[:i + 1]
	return todays


def active_season(property: str, date, room_type: str | None = None):
	"""The season on top for `date` and this room type (season_stack), or None."""
	stack = season_stack(seasons_between(property, date, date), date, room_type)
	return stack[0] if stack else None


def season_occupancy_rate(rt, season, adults: int, children: int, date=None) -> Decimal:
	"""An Absolute season priced by occupancy: its value is the room at the room type's
	base occupancy and the guests above it pay the season's extra_adult_price / child_price,
	by the same rules as occupancy_rate (children_within_base_occupancy included)."""
	card = frappe._dict(rt.as_dict() if hasattr(rt, "as_dict") else rt)
	card.update(base_price=season.adjustment_value, extra_adult_price=season.extra_adult_price,
	            child_price=season.child_price, single_occupancy_price=None,
	            small_group_max_adults=None, small_group_price_per_adult=None)
	return occupancy_rate(card, adults, children, date, allow_small_group=False)


def season_stack_rate(stack: list, date, base: Decimal, rt=None, *,
                      adults: int | None = None, children: int | None = None) -> Decimal:
	"""`base` through a season_stack, from the bottom up: the Absolute at the
	bottom sets the night (for the party, when it is priced by occupancy and
	the room type and `adults` are given) and each Percent or Amount over it
	moves the price it finds."""
	rate = base
	for s in reversed(stack):
		v = _dec(s.adjustment_value)
		if s.adjustment_type == "Percent":
			rate = rate * (Decimal(1) + v / Decimal(100))
		elif s.adjustment_type == "Amount":
			rate = rate + v
		elif s.get("priced_by_occupancy") and rt is not None and adults is not None:
			rate = season_occupancy_rate(rt, s, adults, children or 0, date)
		else:
			rate = v
	return rate


def season_adjust(property: str, date, base: Decimal,
                  room_type: str | None = None, *,
                  adults: int | None = None, children: int | None = None) -> Decimal:
	"""`base` after the seasons covering `date` for this room type.

	A Percent or an Amount moves the price already in force that night (the
	season under it), not the room type's base price: +20% on a 190 night is
	228. An Absolute season priced by occupancy (`priced_by_occupancy`) prices
	the party instead of replacing `base`: pass the room type and `adults`
	(and `children`)."""
	# read once a list: for every night of every stay in house, the same few (76B)
	seasons = once(("seasons", property, str(date)), lambda: seasons_between(property, date, date))
	stack = season_stack(seasons, date, room_type)
	if not stack:
		return base
	rt = frappe.get_cached_doc("Room Type", room_type) if room_type else None
	return season_stack_rate(stack, date, base, rt, adults=adults, children=children)


def active_holiday_package(property: str, check_in, check_out,
                           room_type: str | None = None):
	"""The active Holiday Package that prices this stay, or None.

	A stay qualifies for a holiday package when:
	1. Stay dates fall within package bounds (start_date <= check_in, last_night <= end_date).
	2. Stay meets or exceeds package minimum_nights.
	3. Room-type specific package beats house-wide, priority breaks ties.
	"""
	from frappe.utils import add_days, date_diff, getdate

	nights = max(1, int(date_diff(check_out, check_in) or 0))
	last_night = add_days(check_in, nights - 1)

	packages = frappe.get_all(
		"Holiday Package",
		filters={
			"property": property,
			"disabled": 0,
			"start_date": ("<=", last_night),
			"end_date": (">=", check_in),
			"room_type": ("in", [room_type, "", None]),
		},
		fields=["name", "package_name", "room_type", "start_date", "end_date",
		        "package_nights", "minimum_nights", "extra_night_percent", "extra_night_price",
		        "price_1_pax", "price_2_pax", "price_3_pax",
		        "price_4_pax", "price_5_pax", "extra_adult_price", "child_price",
		        "flyer_image", "ota_strategy", "ota_daily_rate", "advance_percent",
		        "non_refundable", "inclusions", "priority"],
		order_by="priority desc",
	)
	if not packages:
		return None

	valid = []
	for p in packages:
		# If any night of the stay falls within the package window [start_date, end_date], the package applies
		if getdate(check_in) <= getdate(p.end_date) and getdate(last_night) >= getdate(p.start_date):
			valid.append(p)

	if not valid:
		return None

	return max(valid, key=lambda x: (1 if x.room_type else 0, float(x.priority or 0)))


def package_covering_date(property: str, date, room_type: str | None = None):
	"""The Holiday Package covering this single date, or None."""
	packages = frappe.get_all(
		"Holiday Package",
		filters={
			"property": property,
			"disabled": 0,
			"start_date": ("<=", date),
			"end_date": (">=", date),
			"room_type": ("in", [room_type, "", None]),
		},
		fields=["name", "package_name", "room_type", "start_date", "end_date",
		        "package_nights", "minimum_nights", "extra_night_percent", "extra_night_price",
		        "price_1_pax", "price_2_pax", "price_3_pax",
		        "price_4_pax", "price_5_pax", "extra_adult_price", "child_price",
		        "flyer_image", "ota_strategy", "ota_daily_rate", "priority"],
		order_by="priority desc",
	)
	if not packages:
		return None
	return max(packages, key=lambda x: (1 if x.room_type else 0, float(x.priority or 0)))


def room_gst_rate(property: str, room_type_doc, nightly_rate: Decimal) -> Decimal:
	"""Room-night tax rate, resolved by the property's localization pack
	(India = GST slab/fixed; other countries = their own). Kept named
	room_gst_rate for its many callers; the logic lives in the pack."""
	from kamra.localization import pack_for
	return pack_for(property).calculate_room_tax(
		property, room_type_doc, nightly_rate)


def rates_include_tax(property: str) -> bool:
	return bool(frappe.get_cached_doc("Property", property).get("rates_include_tax"))


_RULE_DEFAULTS = {"min_stay_arrival": 1, "min_stay_through": 1, "max_stay": 0,
                  "closed_to_arrival": False, "closed_to_departure": False,
                  "stop_sell": False, "rule": None}


def _stay_rule_sources(property: str, room_type: str | None, rate_plan: str | None,
                       date_from, date_to, property_floor: bool):
	"""(property floor, seasons, restrictions) for a date range, in at most
	three queries: the property's floor and default rate plan together, then
	the seasons, then the restrictions of this room type (or all) and plan."""
	floor, default_plan = 0, None
	if property_floor or not rate_plan:
		row = frappe.db.sql(
			"""SELECT p.minimum_nights,
			          (SELECT rp.name FROM `tabRate Plan` rp
			            WHERE rp.property = p.name AND rp.is_default = 1 AND rp.disabled = 0
			            ORDER BY rp.creation LIMIT 1) AS default_plan
			   FROM `tabProperty` p WHERE p.name = %(p)s""", {"p": property}, as_dict=True)
		if row:
			floor = int(row[0].minimum_nights or 0) if property_floor else 0
			default_plan = row[0].default_plan
	types = ("", room_type) if room_type else ("",)
	seasons = frappe.db.sql(
		"""SELECT season_name, start_date, end_date, days_of_week, minimum_nights,
		          non_refundable, full_payment, no_small_group, is_holiday, advance_percent
		   FROM `tabSeason`
		   WHERE property = %(p)s AND disabled = 0 AND start_date <= %(to)s
		     AND end_date >= %(from)s AND COALESCE(room_type, '') IN %(types)s""",
		{"p": property, "from": date_from, "to": date_to, "types": types}, as_dict=True)
	plan = rate_plan or default_plan
	restrictions = frappe.db.sql(
		"""SELECT name, date_from, date_to, days_of_week, stop_sell, closed_to_arrival,
		          closed_to_departure, min_stay_arrival, min_stay_through, max_stay
		   FROM `tabChannel Restriction`
		   WHERE property = %(p)s AND disabled = 0 AND date_from <= %(to)s
		     AND date_to >= %(from)s AND COALESCE(room_type, '') IN %(types)s
		     AND COALESCE(rate_plan, '') IN %(plans)s
		   ORDER BY creation""",
		{"p": property, "from": date_from, "to": date_to, "types": types,
		 "plans": ("", plan) if plan else ("",)}, as_dict=True)
	return floor, seasons, restrictions


def _rules_by_day(floor: int, seasons, restrictions, date_from, date_to) -> dict[str, dict]:
	"""Per day: the stay_rules_by_day keys, plus the rule behind the arrival
	minimum and the one behind the through minimum, kept apart so a stay
	names the rule that actually binds it."""
	start, end = getdate(date_from), getdate(date_to)
	out = {}
	for offset in range((end - start).days + 1):
		day = type(start).fromordinal(start.toordinal() + offset)
		abbr = day.strftime("%a").lower()
		r = dict(_RULE_DEFAULTS, min_stay_through=max(1, floor),
		         arrival_rule=None, through_rule=None)
		for s in seasons:
			if getdate(s.start_date) <= day <= getdate(s.end_date) and days_cover(s.days_of_week, abbr):
				if int(s.minimum_nights or 0) > r["min_stay_through"]:
					r["min_stay_through"], r["through_rule"] = int(s.minimum_nights), s.season_name
		for x in restrictions:
			if not (getdate(x.date_from) <= day <= getdate(x.date_to) and days_cover(x.days_of_week, abbr)):
				continue
			label = f"Restriction {x.name}"
			if int(x.min_stay_arrival or 0) > r["min_stay_arrival"]:
				r["min_stay_arrival"], r["arrival_rule"] = int(x.min_stay_arrival), label
			if int(x.min_stay_through or 0) > r["min_stay_through"]:
				r["min_stay_through"], r["through_rule"] = int(x.min_stay_through), label
			if int(x.max_stay or 0) and (not r["max_stay"] or int(x.max_stay) < r["max_stay"]):
				r["max_stay"] = int(x.max_stay)
			for flag in ("closed_to_arrival", "closed_to_departure", "stop_sell"):
				r[flag] = r[flag] or bool(x.get(flag))
		r["rule"] = (r["arrival_rule"] if r["min_stay_arrival"] > r["min_stay_through"]
		             else r["through_rule"])
		out[str(day)] = r
	return out


def stay_rules_by_day(property: str, room_type: str | None, rate_plan: str | None, date_from, date_to,
                      property_floor: bool = True) -> dict[str, dict]:
	"""The stay rules of each day in [date_from, date_to], both included:
	{"min_stay_arrival": int, "min_stay_through": int, "max_stay": int,
	"closed_to_arrival": bool, "closed_to_departure": bool, "stop_sell": bool,
	"rule": str | None}, keyed by ISO date.

	Sources: Property.minimum_nights as a through minimum (when
	property_floor), each active Season (its minimum_nights as a through
	minimum, with its room type and days of week) and each active Channel
	Restriction (blank or this room type; blank or this rate plan - with no
	rate plan, blank or the property's default plan; its days of week).
	Minimums take the highest, max_stay the lowest that is not 0, the flags
	are OR-ed. Defaults: 1, 1, 0, False, False, False. `rule` is the season
	name, or "Restriction <name>", that sets the highest minimum. At most
	three queries, however many days."""
	floor, seasons, restrictions = _stay_rule_sources(
		property, room_type, rate_plan, date_from, date_to, property_floor)
	return {day: {k: r[k] for k in _RULE_DEFAULTS}
	        for day, r in _rules_by_day(floor, seasons, restrictions, date_from, date_to).items()}
LEVY_PERCENT = "Percent of room rate"


def levy_is_percent(prop) -> bool:
	"""The levy is a % of the room rate (the default), not a fixed amount."""
	return (prop.get("room_levy_basis") or LEVY_PERCENT) == LEVY_PERCENT


def levy_people(prop, adults, children, free_children=0) -> int:
	"""Who a per-person levy counts: the adults, and the children who are not
	exempt - all of them, or those over the property's exempt age
	(`free_children` of the billable `children` are at or under it)."""
	people = max(cint(adults), 0)
	if not cint(prop.get("room_levy_children_exempt")):
		people += max(cint(children) - max(cint(free_children), 0), 0)
	return people


def fixed_levy_night(prop, adults, children, exempt=False, room_type=None,
                     free_children=0) -> Decimal:
	"""One night of a fixed levy (city tax per person or per room night),
	before tax. 0 when the levy is a % or the stay is exempt. A room type with
	its own levy amount (a category the city taxes differently) replaces the
	property's."""
	if exempt or levy_is_percent(prop):
		return Decimal(0)
	amount = _dec(prop.get("room_levy_amount"))
	if room_type:
		own = _dec(frappe.db.get_value("Room Type", room_type, "room_levy_amount"))
		if own > 0:
			amount = own
	if prop.get("room_levy_basis") == "Per person per night":
		amount *= levy_people(prop, adults, children, free_children)
	return amount


def fixed_levy_nights(prop, nights: int) -> int:
	"""How many of the stay's nights a fixed levy is charged for: all of
	them, or the first `room_levy_max_nights` (e.g. 21 in Duesseldorf)."""
	cap = cint(prop.get("room_levy_max_nights"))
	return min(nights, cap) if cap > 0 else nights


def rates_include_levy(property: str) -> bool:
	"""Do the displayed room prices already contain the room levy? Off - and
	meaningless - when the property charges no levy, or a fixed one."""
	prop = frappe.get_cached_doc("Property", property)
	return (bool(prop.get("rates_include_levy")) and levy_is_percent(prop)
	        and _dec(prop.get("room_levy_percent")) > 0)


def room_rate_digits(property: str) -> int:
	"""Decimals a stored room-night rate keeps.

	A price shown to the guest with the tax (and / or the levy) inside it is
	split by division, and the pieces only add back up to the shown price when
	the pre-tax rate keeps 6 decimals (100 with 10% tax inside is 90.909091;
	stored as 90.91 it bills 100.001). A property that shows prices before tax
	and levy keeps the 2 decimals it always had."""
	return 6 if rates_include_tax(property) or rates_include_levy(property) else 2


def meal_night_net(property: str, plan, adults, children) -> Decimal:
	"""One night of a meal plan before tax - what the quote adds up, the
	booking locks and the folio bills. `plan` is the Meal Plan (or its two
	prices), which carry the F&B tax when the property's rates include tax."""
	price = (int(adults or 0) * _dec(plan.get("price_per_adult"))
	         + int(children or 0) * _dec(plan.get("price_per_child")))
	if rates_include_tax(property):
		from kamra.folio import _fnb_gst
		price /= Decimal(1) + _dec(_fnb_gst(property)) / Decimal(100)
	return price


def over_capacity_net(property: str, charge, gst,
                      tax_included: bool | None = None) -> Decimal:
	"""One night of the agreed extra-guest charge before tax - what the quote
	adds up and the folio bills. The desk types it as it types room prices:
	with the tax inside when the property's rates include tax. `tax_included`
	overrides the setting for a booking already quoted under it."""
	taxed = rates_include_tax(property) if tax_included is None else tax_included
	charge = _dec(charge)
	return charge / (Decimal(1) + _dec(gst) / Decimal(100)) if taxed else charge


def levy_digits(property: str) -> int:
	"""Decimals a posted levy line keeps: 6 only when the levy sits inside the
	displayed price, where it has to add back to that price exactly. Otherwise
	it is a charge on top of the price, in whole cents."""
	return 6 if rates_include_levy(property) else 2


def room_net_rate(property: str, room_type_doc, displayed, over_cap=0, *,
                  tax_included: bool | None = None) -> tuple[Decimal, Decimal]:
	"""(pre-tax room rate, tax %) for one displayed room price.

	The one place a displayed price is split. What the desk types is what the
	guest is shown, and it may contain the room levy and / or the room tax
	(Settings: Displayed rates include tax / the levy). The levy comes out
	first, then the tax, because the levy is a % of the pre-tax rate and the
	tax is a % of the rate plus the levy (unless the levy is untaxed):

	    levy taxed:     price = net x (1 + levy) x (1 + tax)
	    levy untaxed:   price = net x (1 + tax + levy)

	The tax slab reads the price without the levy, the same basis it reads
	when only tax is included. `over_cap` is the night's agreed extra-bed
	amount: it bills as its own line but counts toward the slab. With neither
	included the price is the rate and nothing else changes.
	`tax_included` overrides the property's setting for a price that is
	always tax-inclusive (an OTA's total)."""
	displayed, over_cap = _dec(displayed), _dec(over_cap)
	taxed = rates_include_tax(property) if tax_included is None else tax_included
	prop = frappe.get_cached_doc("Property", property)
	levy = (_dec(prop.get("room_levy_percent")) / Decimal(100)
	        if rates_include_levy(property) else Decimal(0))
	if not levy:
		gst = room_gst_rate(property, room_type_doc, displayed + over_cap)
		return (displayed / (Decimal(1) + gst / Decimal(100)) if taxed else displayed), gst
	levy_taxed = cint(prop.get("room_levy_taxable")
	                  if prop.get("room_levy_taxable") is not None else 1)
	if not taxed or levy_taxed:
		without_levy = displayed / (Decimal(1) + levy)
		gst = room_gst_rate(property, room_type_doc, without_levy + over_cap)
		return (without_levy / (Decimal(1) + gst / Decimal(100)) if taxed else without_levy), gst
	# tax and an untaxed levy are both inside: the slab reads net x (1 + tax),
	# which depends on the tax it picks, so let the two settle
	gst = room_gst_rate(property, room_type_doc, displayed + over_cap)
	for _round in range(4):
		net = displayed / (Decimal(1) + gst / Decimal(100) + levy)
		again = room_gst_rate(property, room_type_doc,
		                      net * (Decimal(1) + gst / Decimal(100)) + over_cap)
		if again == gst:
			break
		gst = again
	return displayed / (Decimal(1) + gst / Decimal(100) + levy), gst


def room_displayed_rate(property: str, net, gst, *,
                        tax_included: bool | None = None) -> Decimal:
	"""The price a guest is shown for a pre-tax room rate: room_net_rate
	backwards, for the places that need the displayed figure from a net one."""
	net, gst = _dec(net), _dec(gst)
	taxed = rates_include_tax(property) if tax_included is None else tax_included
	prop = frappe.get_cached_doc("Property", property)
	levy = (_dec(prop.get("room_levy_percent")) / Decimal(100)
	        if rates_include_levy(property) else Decimal(0))
	tax = Decimal(1) + gst / Decimal(100)
	if not levy:
		return net * tax if taxed else net
	if not taxed:
		return net * (Decimal(1) + levy)
	levy_taxed = cint(prop.get("room_levy_taxable")
	                  if prop.get("room_levy_taxable") is not None else 1)
	if levy_taxed:
		return net * (Decimal(1) + levy) * tax
	return net * (tax + levy)


def stay_season_rules(property: str, check_in, check_out,
                      room_type: str | None = None, rate_plan: str | None = None) -> dict:
	"""The strictest season rules a stay runs into.

	Peak dates carry more than a price: New Year wants a two-night minimum,
	December wants no refunds. Those live on the Season that already prices
	the date, so one record covers the whole rule rather than a separate
	calendar nobody remembers to update.

	Returns the longest minimum stay any covered night asks for, whether any
	of them is non-refundable or wants full payment on booking, whether one
	switches the small-group rate off, and the holiday the stay touches.

	The stay restrictions join in (stay_rules_by_day, without the property's
	floor): `minimum_nights` also takes each night's through minimum and the
	arrival day's arrival minimum, and names its rule in `minimum_rule`;
	`max_stay` and `closed_to_arrival` are the arrival day's,
	`closed_to_departure` the check-out day's and `stop_sell` any night's.
	`season` keeps its meaning: the season with the longest minimum.
	"""
	nights = max(1, int(date_diff(check_out, check_in) or 0))
	departure = check_out if getdate(check_out) > getdate(check_in) else add_days(check_in, nights)
	_floor, seasons, restrictions = _stay_rule_sources(
		property, room_type, rate_plan, check_in, departure, property_floor=False)
	min_nights, non_refundable, named = 0, False, None
	advance_pct, advance_season = 0.0, None
	full_payment = no_small_group = False
	holiday = None
	for i in range(nights):
		date = add_days(check_in, i)
		day_abbr = getdate(date).strftime("%a").lower()
		for s in seasons:
			if not (getdate(s.start_date) <= getdate(date) <= getdate(s.end_date)):
				continue
			if not days_cover(s.days_of_week, day_abbr):
				continue
			if int(s.minimum_nights or 0) > min_nights:
				min_nights, named = int(s.minimum_nights), s.season_name
			if s.non_refundable:
				non_refundable = True
			full_payment = full_payment or bool(s.full_payment)
			if float(s.advance_percent or 0) > advance_pct:
				advance_pct = float(s.advance_percent)
				advance_season = s.season_name
			no_small_group = no_small_group or bool(s.no_small_group)
			if s.is_holiday and not holiday:
				holiday = s.season_name

	pkg = active_holiday_package(property, check_in, check_out, room_type)
	if pkg:
		pkg_nights = int(getattr(pkg, "package_nights", None) or getattr(pkg, "minimum_nights", None) or 1)
		if pkg_nights > min_nights:
			min_nights, named = pkg_nights, pkg.package_name
		if pkg.non_refundable:
			non_refundable = True
		if float(pkg.advance_percent or 0) > advance_pct:
			advance_pct = float(pkg.advance_percent)
			advance_season = pkg.package_name
		holiday = pkg.package_name

	days = _rules_by_day(0, seasons, restrictions, check_in, departure)
	arrival = days[str(getdate(check_in))]
	minimum, minimum_rule = min_nights, named
	if arrival["min_stay_arrival"] > max(minimum, 1):
		minimum, minimum_rule = arrival["min_stay_arrival"], arrival["arrival_rule"]
	for i in range(nights):
		night = days[str(getdate(add_days(check_in, i)))]
		if night["min_stay_through"] > max(minimum, 1):
			minimum, minimum_rule = night["min_stay_through"], night["through_rule"]
	return {"minimum_nights": minimum, "non_refundable": non_refundable,
	        "season": named, "nights": nights, "full_payment": full_payment,
	        "no_small_group": no_small_group, "is_holiday": bool(holiday),
	        "holiday": holiday, "advance_percent": advance_pct,
	        "advance_season": advance_season, "minimum_rule": minimum_rule,
	        "max_stay": arrival["max_stay"],
	        "closed_to_arrival": arrival["closed_to_arrival"],
	        "closed_to_departure": days[str(getdate(departure))]["closed_to_departure"],
	        "stop_sell": any(days[str(getdate(add_days(check_in, i)))]["stop_sell"]
	                         for i in range(nights)),
	        "package": pkg.package_name if pkg else None}


# ── Stay restrictions (Rate Restriction, #530) ──────────────────────────────
# Per rate plan, room type and dates, with a day list for day-of-week
# overrides. Overlapping rules take the strictest value. Min / max nights
# and closed to arrival read the arrival date (Channex min_stay_arrival),
# closed to departure the departure date, stop-sell every night stayed.

def restriction_rules(property: str, room_type: str | None, rate_plan: str | None,
                      start, end, any_plan: bool = False) -> list:
	"""The enabled Rate Restrictions touching [start, end] for this room type
	and plan (blank fields on a rule mean every type / every plan).
	any_plan: every plan's rules (the rate calendar lists them all)."""
	filters = {"property": property, "disabled": 0,
	           "start_date": ("<=", end), "end_date": (">=", start)}
	if room_type:
		filters["room_type"] = ("in", [room_type, "", None])
	if not any_plan:
		filters["rate_plan"] = ("in", [rate_plan or "", "", None])
	return frappe.get_all(
		"Rate Restriction", filters=filters,
		fields=["name", "restriction_name", "rate_plan", "room_type", "start_date",
		        "end_date", "days_of_week", "min_nights", "max_nights",
		        "closed_to_arrival", "closed_to_departure", "stop_sell"])


def rules_on(rules: list, date) -> list:
	day = getdate(date)
	abbr = day.strftime("%a").lower()
	return [r for r in rules if getdate(r.start_date) <= day <= getdate(r.end_date)
	        and days_cover(r.days_of_week, abbr)]


def day_restrictions(rules: list, date) -> dict:
	"""The strictest of the rules on one date. max_nights 0 = no maximum."""
	on = rules_on(rules, date)
	maxes = [cint(r.max_nights) for r in on if cint(r.max_nights)]
	return {"min_nights": max([cint(r.min_nights) for r in on], default=0),
	        "max_nights": min(maxes, default=0),
	        "closed_to_arrival": any(r.closed_to_arrival for r in on),
	        "closed_to_departure": any(r.closed_to_departure for r in on),
	        "stop_sell": any(r.stop_sell for r in on)}


def _day_said(value) -> str:
	"""A date in a reason the booking page shows the guest, as their language writes it."""
	from kamra.guest_text import guest_date
	return guest_date(value, frappe.local.lang)


def stay_restriction_error(property: str, room_type: str, rate_plan: str | None,
                           check_in, check_out, short_stay: bool = False) -> str | None:
	"""Why this stay breaks a restriction, or None when it doesn't.
	short_stay: the desk agreed fewer nights than the minimum (D-HR-202), so only
	the minimum is let through."""
	nights = date_diff(check_out, check_in)
	if nights <= 0:
		return None  # ponytail: day use is not restricted; add when a property asks
	rules = restriction_rules(property, room_type, rate_plan, check_in, check_out)
	if not rules:
		return None
	for i in range(nights):
		d = add_days(check_in, i)
		if day_restrictions(rules, d)["stop_sell"]:
			return _("{0} is closed for sale on {1}.").format(
				rate_plan or _("This room type"), _day_said(d))
	arrival = day_restrictions(rules, check_in)
	if arrival["closed_to_arrival"]:
		return _("Arrivals are closed on {0}.").format(_day_said(check_in))
	if arrival["min_nights"] > nights and not short_stay:
		return _("A stay arriving on {0} needs at least {1} nights.").format(
			_day_said(check_in), arrival["min_nights"])
	if arrival["max_nights"] and nights > arrival["max_nights"]:
		return _("A stay arriving on {0} can be at most {1} nights.").format(
			_day_said(check_in), arrival["max_nights"])
	if day_restrictions(rules, check_out)["closed_to_departure"]:
		return _("Departures are closed on {0}.").format(_day_said(check_out))
	return None


def assert_stay_restrictions(property: str, room_type: str, rate_plan: str | None,
                             check_in, check_out, short_stay: bool = False) -> None:
	why = stay_restriction_error(property, room_type, rate_plan, check_in, check_out, short_stay)
	if why:
		frappe.throw(why, title=_("Stay restriction"))


def stay_minimum(property: str, room_type: str, rate_plan: str | None, check_in, check_out,
                 company: str | None = None) -> int:
	"""The fewest nights these dates are sold for: the highest of the minimums that
	refuse a booking (the property's own, a season's or a Channel Restriction's, a
	Rate Restriction's). 0 for a day use, which has none. A company with no plan named
	is also held to the plan it negotiated, the one its booking is saved on."""
	if date_diff(check_out, check_in) <= 0:
		return 0
	plans = [rate_plan or None]
	if not rate_plan and company:
		plans.append(negotiated_rate_plan(property, company) or None)
	need = cint(frappe.db.get_value("Property", property, "minimum_nights")) or 1
	for plan in dict.fromkeys(plans):
		rules = restriction_rules(property, room_type, plan, check_in, check_in)
		need = max(need, day_restrictions(rules, check_in)["min_nights"],
		           stay_season_rules(property, check_in, check_out, room_type, plan)["minimum_nights"])
	return need


def is_short_stay(property: str, room_type: str, rate_plan: str | None, check_in, check_out,
                  company: str | None = None) -> bool:
	"""Whether the stay is shorter than a minimum that would refuse it, or that would
	change its price: a smaller room type's own, which would take that room out of
	priced_party (HR-483) and sell the bigger one for less than it was quoted at."""
	nights = date_diff(check_out, check_in)
	if nights <= 0:
		return False
	if nights < stay_minimum(property, room_type, rate_plan, check_in, check_out, company):
		return True
	return any(nights < stay_minimum(property, smaller, None, check_in, check_out)
	           for smaller in smaller_room_types(property, frappe.get_cached_doc("Room Type", room_type)))


def advance_percent(property: str, stay_rules: dict) -> tuple[float, str | None]:
	"""The advance % a booking owes and the season that set it.

	A season on the stay's dates with an advance % sets it (the highest
	one when the stay crosses seasons, as the other season rules take the
	strictest); otherwise the property's usual "Deposit expected at
	booking". (pct, season name or None)."""
	season = float(stay_rules.get("advance_percent") or 0)
	if season > 0:
		return season, stay_rules.get("advance_season")
	return float(frappe.get_cached_value("Property", property,
	                                     "deposit_pct") or 0), None


def advance_digits(currency: str | None) -> int:
	"""Decimals an advance is kept in: two, or the currency's own where it has
	more (a dinar's fils). Never fewer than two: a bill can carry cents even
	where the screens show whole money, and an advance rounded below its bill
	would leave it unsettled."""
	from kamra.ledger import currency_digits
	return max(2, currency_digits(currency))


def advance_round(value, currency: str | None) -> float:
	"""An advance figure in its currency's advance decimals. At two it rounds
	as advances always have: a bill ending in half a cent can't be settled in
	cents whichever way that goes (#753). Beyond two, half up."""
	digits = advance_digits(currency)
	if digits == 2:
		return round(float(value or 0), 2)
	from kamra.ledger import round_to
	return round_to(value, digits)


def advance_amount(property: str | None, total, pct: float | None = None) -> float:
	"""An advance figure at this hotel: pct% of total, or total itself."""
	from kamra.ledger import home_currency
	currency = home_currency(property) if property else None
	value = total
	if pct is not None and advance_digits(currency) == 2:
		# the float arithmetic advances have always used: an exact product
		# would move some half cents by one
		value = float(total or 0) * pct / 100
	elif pct is not None:
		value = Decimal(str(total or 0)) * Decimal(str(pct)) / 100
	return advance_round(value, currency)


def voucher_refusal(v, today=None) -> str | None:
	"""Why this voucher cannot be used on a new booking today (None when it
	can): switched off, outside its dates, or used up. The one rule both the
	check of a code (validate_voucher) and the booking form's list of vouchers
	(active_vouchers) read. `v`: the voucher's doc or row."""
	today = getdate(today or nowdate())
	if v.disabled:
		return _("Voucher {0} is no longer active.").format(v.voucher_code)
	if v.valid_from and getdate(v.valid_from) > today:
		return _("Voucher {0} starts on {1}.").format(v.voucher_code, v.valid_from)
	if v.valid_to and getdate(v.valid_to) < today:
		return _("Voucher {0} expired on {1}.").format(v.voucher_code, v.valid_to)
	used = v.times_used or 0
	held = frappe.flags.kamra_held_voucher
	if held and v.name == held:
		used -= 1  # the use of the guest's own unpaid booking (public_api.search_stay, held_token)
	if v.max_uses and used >= v.max_uses:
		return _("Voucher {0} has been fully redeemed.").format(v.voucher_code)
	return None


def active_vouchers(property: str) -> list[dict]:
	"""The property's vouchers a new booking can use today, by code. Each says
	its minimum nights: that depends on the stay, so the form checks it."""
	rows = frappe.get_all(
		"Discount Voucher", filters={"property": property},
		fields=["name", "voucher_code", "discount_type", "value", "valid_from", "valid_to",
		        "min_nights", "max_uses", "times_used", "disabled"],
		order_by="voucher_code asc")
	return [{"code": v.voucher_code, "discount_type": v.discount_type,
	         "value": float(v.value or 0), "min_nights": int(v.min_nights or 1)}
	        for v in rows if not voucher_refusal(v)]


def validate_voucher(property: str, voucher_code: str, nights: int,
                     check_limits: bool = True, check_nights: bool = True):
	"""Return the voucher doc if valid, else throw with a guest-readable reason.

	check_limits=False skips the active flag, validity dates and use limit.
	Re-pricing a booking that already holds the voucher passes it: the
	booking was accepted when it was made, and its own use would otherwise
	count against the limit (or the voucher would have expired since).
	check_nights=False skips its minimum stay."""
	name = frappe.db.get_value(
		"Discount Voucher",
		{"property": property, "voucher_code": voucher_code.strip().upper()},
	)
	if not name:
		frappe.throw(_("Voucher '{0}' does not exist.").format(voucher_code))
	v = frappe.get_doc("Discount Voucher", name)
	why = voucher_refusal(v) if check_limits else None
	if why:
		frappe.throw(why)
	if check_nights and nights < (v.min_nights or 1):
		frappe.throw(
			_("Voucher {0} needs a stay of at least {1} nights.").format(v.voucher_code, v.min_nights)
		)
	return v


def consume_voucher_use(voucher: str) -> None:
	"""Count one redemption, under a lock, and refuse a code that is used up.

	The check in validate_voucher is only the friendly early answer. Two
	bookings can both pass it. This update runs in the same transaction as
	the booking and only increments while the code is still under its cap
	(max_uses 0 means unlimited).
	"""
	row = frappe.db.sql(
		"""SELECT voucher_code, IFNULL(max_uses, 0), IFNULL(times_used, 0)
		   FROM `tabDiscount Voucher` WHERE name = %s FOR UPDATE""",
		voucher)
	if not row:
		frappe.throw(_("Voucher '{0}' does not exist.").format(voucher))
	code, max_uses, times_used = row[0][0], int(row[0][1] or 0), int(row[0][2] or 0)
	if max_uses and times_used >= max_uses:
		frappe.throw(_("Voucher {0} has been fully redeemed.").format(code))
	frappe.db.sql(
		"""UPDATE `tabDiscount Voucher`
		   SET times_used = COALESCE(times_used, 0) + 1
		   WHERE name = %s
		     AND (IFNULL(max_uses, 0) = 0 OR COALESCE(times_used, 0) < max_uses)""",
		voucher)


def apply_rate_plan(rate_plan: str | None, room_total: Decimal) -> Decimal:
	"""The stay's room total after its rate plan's modifier.

	The plan works on the whole stay's (season- and occupancy-priced) room
	total: Percent scales it, Amount adds to it, Absolute replaces it. The
	quote calls this, and so does the folio when it posts a night, so a
	booking and its room nights can never disagree about the plan.
	"""
	room_total = _dec(room_total)
	if not rate_plan:
		return room_total
	rp = frappe.get_doc("Rate Plan", rate_plan)
	v = _dec(rp.modifier_value)
	if rp.modifier_type == "Percent":
		return room_total * (Decimal(1) + v / Decimal(100))
	if rp.modifier_type == "Amount":
		return room_total + v
	if rp.modifier_type == "Absolute":
		return v
	return room_total


def rate_plan_factor(rate_plan: str | None, room_total: Decimal) -> Decimal:
	"""What each night of a stay is multiplied by under its rate plan.

	The quote applies the plan to the stay total and scales the room tax by
	the same ratio, which spreads the plan over the nights in proportion to
	their rates. A night's share of the planned total is therefore its rate
	times this factor - the folio uses it so each posted room night is
	exactly the night the guest was quoted."""
	room_total = _dec(room_total)
	if not rate_plan or not room_total:
		return Decimal(1)
	return apply_rate_plan(rate_plan, room_total) / room_total


def negotiated_rate_plan(property: str, company: str | None) -> str | None:
	"""The rate plan a company negotiated, as it applies at *property*.

	Corporate Accounts are chain-wide but rate plans belong to a property:
	the company's plan applies when it is this property's (and enabled);
	at a sister property the plan with the same code stands in for it.
	None when the company has no plan, or none fits here."""
	if not company:
		return None
	plan = frappe.db.get_value("Corporate Account", company,
	                           "negotiated_rate_plan")
	if not plan:
		return None
	rp = frappe.db.get_value("Rate Plan", plan,
	                         ["name", "property", "code", "disabled"],
	                         as_dict=True)
	if not rp:
		return None
	if rp.property == property:
		return None if rp.disabled else rp.name
	if rp.code:
		return frappe.db.get_value(
			"Rate Plan", {"property": property, "code": rp.code, "disabled": 0},
			"name")
	return None


# A typed nightly price is a sanity-checked figure, not a free-for-all: the
# bound is far above any real room rate in any currency but stops a stray
# digit string (or an overflow probe) from reaching the ledger.
MAX_NIGHT_PRICE = Decimal("100000000")


def refuse_with_night_prices(what: str):
	"""Nights priced by hand and `what` both set the room price: say so."""
	frappe.throw(
		_("Nightly prices typed by hand cannot be combined with {0}. "
		  "Clear the typed prices, or remove {0}.").format(what),
		title=_("Prices typed by hand"))


def normalize_night_prices(night_prices, check_in_date, check_out_date) -> dict:
	"""Validate the nightly prices a desk typed: [{date, price}, ...] (a JSON
	string works too). Returns {"YYYY-MM-DD": Decimal} - empty when none were
	typed. Nothing is coerced or dropped: a malformed payload, a date outside
	the stay, a repeated date, or a price that is not a finite number above
	zero (with at most 2 decimals) is refused with the reason."""
	if night_prices in (None, "", [], {}):
		return {}
	if isinstance(night_prices, str):
		try:
			night_prices = frappe.parse_json(night_prices)
		except Exception:
			frappe.throw(_("night_prices must be a list of {date, price}."))
	if not isinstance(night_prices, (list, tuple)):
		frappe.throw(_("night_prices must be a list of {date, price}."))
	if date_diff(check_out_date, check_in_date) < 1:
		frappe.throw(_("Nightly prices need an overnight stay; a day-use stay is priced by its time slot."))
	first, last = getdate(check_in_date), getdate(check_out_date)
	out: dict = {}
	for row in night_prices:
		if not isinstance(row, dict) or set(row) != {"date", "price"}:
			frappe.throw(_("Each night price must be exactly {date, price}."))
		try:
			day = getdate(row["date"])
		except Exception:
			day = None
		if not day or not isinstance(row["date"], str):
			frappe.throw(_("{0} is not a valid night.").format(row["date"]))
		if not first <= day < last:
			frappe.throw(_("{0} is not a night of this stay ({1} to {2}).").format(
				day, first, last))
		if str(day) in out:
			frappe.throw(_("The night {0} is priced twice.").format(day))
		raw = row["price"]
		if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
			frappe.throw(_("The price for {0} must be a number.").format(day))
		try:
			price = Decimal(str(raw).strip())
		except Exception:
			frappe.throw(_("The price for {0} must be a number.").format(day))
		if not price.is_finite() or price <= 0:
			frappe.throw(_("The price for {0} must be above zero.").format(day))
		if price > MAX_NIGHT_PRICE:
			from kamra.localization import money_text
			frappe.throw(_("The price for {0} is above the highest price Kamra accepts ({1}).").format(
				day, money_text(None, MAX_NIGHT_PRICE)))
		if price.as_tuple().exponent < -2:
			frappe.throw(_("The price for {0} can have at most 2 decimals.").format(day))
		out[str(day)] = price
	return out


def full_occupancy(rt) -> int:
	"""The most guests a room type sleeps: its total occupants, else its
	adults capacity; 0 when neither is set."""
	return int(rt.get("max_total_occupants") or rt.get("adults_capacity") or 0)


def smaller_room_types(property: str, rt) -> list[str]:
	"""The enabled room types of `property` that sleep fewer guests than `rt`,
	by name - the rooms whose free stock keeps `rt` at its full-room price for
	a smaller party (HR-483). [] when `rt` does not ask for that rule."""
	if not cint(rt.get("full_price_while_smaller_free")):
		return []
	full = full_occupancy(rt)
	out = []
	for row in frappe.get_all(
			"Room Type", filters={"property": property, "disabled": 0, "name": ["!=", rt.name]},
			fields=["name", "max_total_occupants", "adults_capacity"], order_by="name asc"):
		if full_occupancy(row) < full:
			out.append(row.name)
	return out


def stay_rules_refusal(prop, rules: dict, check_in_date, check_out_date,
                       short_stay: bool = False) -> tuple[str | None, int | None]:
	"""Why the stay rules of these dates (a quote's "stay_rules": seasons and
	stay restrictions, the ones a channel manager is sent) refuse the stay -
	closed to new bookings, arrival or departure closed, too short, too long -
	as the booking page says it; (None, None) when they allow it. The second
	value is the nights the stay needs, only when it is too short. short_stay: a
	stay of fewer nights the desk agreed; the minimum does not refuse it."""
	nights = date_diff(check_out_date, check_in_date)
	need = max(int(rules.get("minimum_nights") or 0),
	           int(prop.get("minimum_nights") or 1))
	season = rules.get("season") if rules.get("minimum_rule") == rules.get("season") else None
	ci_date, co_date = _day_said(check_in_date), _day_said(check_out_date)
	if rules.get("stop_sell"):
		return _("These dates are closed to new bookings."), None
	if rules.get("closed_to_arrival"):
		return _("Arrivals are not possible on {0}.").format(ci_date), None
	if rules.get("closed_to_departure"):
		return _("Departures are not possible on {0}.").format(co_date), None
	if nights < need and not (short_stay and nights > 0):
		return (_("These dates need a stay of at least {0} nights ({1}).").format(need, season)
		        if season else
		        _("These dates need a stay of at least {0} nights.").format(need)), need
	if rules.get("max_stay") and nights > int(rules["max_stay"]):
		most = int(rules["max_stay"])
		return (_("These dates allow a stay of at most 1 night.") if most == 1 else
		        _("These dates allow a stay of at most {0} nights.").format(most)), None
	return None, None


@contextmanager
def arriving_now(property: str, check_in_date, arriving=True):
	"""Prices what it wraps for a guest at the desk with no booking, who takes the
	room now (D-HR-232): room_type_sellable counts only the smaller rooms that can be
	given right then, as for the web past midnight. Only for an arrival on the
	hotel's day, by its clock: a later stay is a booking like any other; and not for
	an agent, which books none."""
	from kamra.api import agent_channel
	from kamra.business_date import hotel_today
	before = frappe.flags.get("kamra_arrives_now")
	if cint(arriving) and not agent_channel() and getdate(check_in_date) == getdate(hotel_today(property)):
		frappe.flags.kamra_arrives_now = (property, str(getdate(check_in_date)))
	try:
		yield
	finally:
		frappe.flags.kamra_arrives_now = before


def room_type_sellable(property: str, room_type: str, check_in_date, check_out_date,
                       adults: int, children: int, exclude: str | list | None = None,
                       short_stay: bool = False) -> bool:
	"""Whether the booking page would offer `room_type` for this stay and party:
	a stay left (`exclude`'s hold not counted), the party within what it sleeps,
	no stay restriction, a price on every night and the stay rules of the dates
	met (HR-483). short_stay: the desk sells it below the minimum, so it would sell
	this room below it too. While a group is being booked with its rooming list
	(api.create_group_with_rooming_list), what its own block holds is still free:
	the block was priced before it was held."""
	from kamra.siu.availability import ready_rooms, stays_left
	stay = (property, room_type, check_in_date, check_out_date)
	if frappe.flags.get("kamra_arrives_now") == (property, str(getdate(check_in_date))):
		# who arrives now, on the web past midnight (public_api._arriving_now) or at the desk (arriving_now), needs a
		# room ready to walk into: one free but dirty, or only by moving a booking, is not a room to give them, so it
		# does not make them pay the bigger one whole
		if not ready_rooms(*stay, exclude=exclude):
			return False
	elif stays_left(*stay, exclude=exclude, for_group=frappe.flags.get("kamra_group_being_booked")) <= 0:
		return False
	rtd = frappe.get_cached_doc("Room Type", room_type)
	if capacity_overflow(rtd, adults, children)[0] != 0:
		return False
	if stay_restriction_error(property, room_type, None, check_in_date, check_out_date, short_stay):
		return False
	log = frappe.local.message_log if hasattr(frappe.local, "message_log") else None
	said = len(log) if log is not None else 0
	try:
		q = quote(property, room_type, check_in_date, check_out_date, adults, children,
		          smaller_room_rule=False, short_stay=short_stay)
	except (NightWithoutPrice, frappe.ValidationError):
		# a refusal: not a room the page would sell, and its reason is not for
		# whoever asked about the other room type. Anything else (a database
		# error...) raises: never the lower price on a doubt
		if log is not None:
			del log[said:]
		return False
	prop = frappe.get_cached_doc("Property", property)
	return stay_rules_refusal(prop, q.get("stay_rules") or {}, check_in_date, check_out_date, short_stay)[0] is None


def priced_party(property: str, rt, adults: int, children: int, check_in_date, check_out_date,
                 exclude: str | list | None = None, short_stay: bool = False) -> tuple[int, int]:
	"""The (adults, children) the room nights of `rt` are priced for: priced_party_why
	without its reason."""
	return priced_party_why(property, rt, adults, children, check_in_date, check_out_date,
	                        exclude, short_stay)[:2]


def priced_party_why(property: str, rt, adults: int, children: int, check_in_date, check_out_date,
                     exclude: str | list | None = None,
                     short_stay: bool = False) -> tuple[int, int, str | None]:
	"""The (adults, children) the room nights of `rt` are priced for (HR-483), and
	the smaller room type that makes it the full room (None when none does):
	a type marked full_price_while_smaller_free prices a party smaller than it
	sleeps as the full room, (full occupancy, 0), while a smaller room type
	that sleeps the party can be sold for the stay; else the party itself.
	`exclude`: a reservation whose hold does not count (the guest's own)."""
	adults, children = cint(adults), cint(children)
	guests = adults + children if cint(rt.get("children_within_base_occupancy")) else adults
	full = full_occupancy(rt)
	if not cint(rt.get("full_price_while_smaller_free")) or not full or guests >= full:
		return adults, children, None
	for smaller in smaller_room_types(property, rt):
		if room_type_sellable(property, smaller, check_in_date, check_out_date,
		                      adults, children, exclude, short_stay):
			return full, 0, smaller
	return adults, children, None


class NightWithoutPrice(frappe.ValidationError):
	"""A night whose own price - the room type, its seasons, a package - is 0
	or less: a price set wrong, never a sale."""


def refuse_night_without_price(rt, date) -> None:
	frappe.throw(
		_("{0} has no price on the night of {1}: it comes to 0 or less. Correct it in Seasons "
		  "or in the room type before selling it.").format(
			rt.get("room_type_name") or rt.name, formatdate(date)),
		NightWithoutPrice, title=_("Night without a price"))


def quote(
	property: str,
	room_type: str,
	check_in_date: str,
	check_out_date: str,
	adults: int = 2,
	children: int = 0,
	meal_plan: str | None = None,
	rate_plan: str | None = None,
	voucher_code: str | None = None,
	check_voucher_limits: bool = True,
	check_voucher_nights: bool = True,
	over_capacity_charge: float = 0,
	exclude_reservation: str | None = None,
	pets: int = 0,
	company: str | None = None,
	agreed_rate: float = 0,
	check_in_time: str | None = None,
	check_out_time: str | None = None,
	night_prices=None,
	check_restrictions: bool = True,
	levy_exempt: bool = False,
	levy_free_children: int = 0,
	require_price: bool = True,
	smaller_room_rule: bool = True,
	smaller_room_exclude: str | list | None = None,
	voucher_amount: float | None = None,
	short_stay: bool = False,
) -> dict:
	"""`voucher_amount`: with a voucher of a fixed amount, the part of it this
	room takes off when one booking of several rooms uses it once (its share,
	never more than the voucher's value); None for the whole value.

	`short_stay`: the desk agreed fewer nights than the minimum (D-HR-202): no
	minimum of nights refuses the stay, nor takes a smaller room out of the rule
	below. Every other restriction holds.

	`require_price`: refuse a stay with a night whose price is 0 or less
	before any discount (NightWithoutPrice). A voucher or a rate plan may still
	bring a priced stay to 0. Only a booking a platform already sold passes
	False.

	`smaller_room_rule`: a room type marked full_price_while_smaller_free
	prices a smaller party as a full room while a smaller room type that
	sleeps it can be sold for the stay (HR-483). The channel sync and a booking
	a platform already sold pass False. `smaller_room_exclude`: a reservation
	(or several: the rooms of one booking) whose hold does not count when looking
	for that smaller room (the guest's own hold); `exclude_reservation` by default. "priced_guests" in the result
	is the party the room was priced for."""
	# a stay for a company is priced on the plan the company negotiated,
	# unless the caller named a plan of its own
	company_plan = False
	if not rate_plan and company:
		rate_plan = negotiated_rate_plan(property, company)
		company_plan = bool(rate_plan)
	nights = date_diff(check_out_date, check_in_date)
	day_use = nights == 0
	if nights < 0:
		frappe.throw(_("Check-out cannot be before check-in."))
	# the desk, the booking engine and agents all quote here; the channel
	# sync and stays already on the books pass False
	if check_restrictions:
		assert_stay_restrictions(property, room_type, rate_plan,
		                         check_in_date, check_out_date, short_stay)

	rt = frappe.get_doc("Room Type", room_type)
	# the party the room nights are priced for (HR-483); meals, the levy, the
	# guests above capacity and the capacity itself go by the real party
	if smaller_room_rule:
		pa, pc = priced_party(property, rt, adults, children, check_in_date,
		                      check_out_date, exclude=smaller_room_exclude or exclude_reservation,
		                      short_stay=short_stay)
	else:
		pa, pc = adults, children
	inclusive = rates_include_tax(property)
	levy_inside = rates_include_levy(property)
	small_ok = small_group_allows_stay(rt, check_in_date, check_out_date)
	# holiday dates can charge a small party the house rate, as a weekend does
	stay_rules = stay_season_rules(property, check_in_date, check_out_date,
	                               room_type, rate_plan)
	if stay_rules["no_small_group"]:
		small_ok = False

	nightly = []
	room_total = Decimal(0)
	room_tax = Decimal(0)
	# Guests above the room's capacity, at the price agreed on this booking:
	# gathered per night so each night is taxed at its own rate.
	night_over_cap = _dec(over_capacity_charge)
	over_cap = Decimal(0)
	over_cap_tax = Decimal(0)
	occ_cache: dict = {}
	# long-stay discount: off each night's rate before tax, so the nights
	# locked on the booking (and billed by the folio) already carry it. A
	# desk-agreed rate is a price a person set and is left alone.
	los = None if agreed_rate else long_stay_rule(property, room_type, nights)
	los_pct = _dec(los.discount_percent) if los else Decimal(0)
	rails = frappe.get_all(
		"Rate Guardrail",
		filters={"property": property, "disabled": 0,
		         "room_type": ("in", [room_type, "", None])},
		fields=["name", "room_type", "floor_price", "days_of_week"]) if los else []
	los_saved = Decimal(0)
	# the nights' floors (net of tax) on a long-stay discounted stay: the
	# rate plan and a voucher stack on top and must not undercut them either
	los_floor = Decimal(0)
	day_use_meta = None
	unpriced = None  # the first night whose own price is 0 or less

	pkg = None if agreed_rate else active_holiday_package(property, check_in_date, check_out_date, room_type)

	# Nights the desk priced by hand. Anything that would also move the room
	# price is refused rather than quietly dropped or stacked on the typed
	# figure: the guest was told that exact price.
	typed = normalize_night_prices(night_prices, check_in_date, check_out_date)
	if typed:
		refused = (
			(voucher_code, _("a voucher")),
			(rate_plan and not company_plan, _("a rate plan")),
			(company_plan, _("the company's negotiated rate plan")),
			(agreed_rate, _("an agreed rate")),
			(los, _("the long-stay discount")),
			(pkg, _("a holiday package")),
		)
		for hit, what in refused:
			if hit:
				refuse_with_night_prices(what)
	if pkg:
		pkg_doc = frappe.get_doc("Holiday Package", pkg.name)
		pkg_nights = int(getattr(pkg, "package_nights", None) or getattr(pkg, "minimum_nights", None) or 1)
		billable_nights = max(nights, 1)

		# The package base covers up to pkg_nights
		pkg_base_rate = pkg_doc.package_price_for(pa, pc, nights=pkg_nights)
		stay_dates = [add_days(check_in_date, i) for i in range(billable_nights)]

		if billable_nights <= pkg_nights:
			base_per_night = (pkg_base_rate / Decimal(billable_nights)).quantize(Decimal("0.01"))
			accum = Decimal(0)
			for i, d in enumerate(stay_dates):
				rate = (pkg_base_rate - accum) if i == billable_nights - 1 else base_per_night
				accum += rate

				unpriced = unpriced or (d if rate <= 0 else None)
				rate, gst = room_net_rate(property, rt, rate, night_over_cap)
				if night_over_cap:
					net = over_capacity_net(property, night_over_cap, gst)
					over_cap += net
					over_cap_tax += net * gst / Decimal(100)

				nightly.append({
					"date": str(d),
					"rate": float(rate),
					"gst_rate": float(gst),
					"demand_premium_pct": 0,
					"package": pkg.package_name,
					"occupancy": 0
				})
				room_total += rate
				room_tax += rate * gst / Decimal(100)
		else:
			# Identify which dates are package dates (prefer inside [start_date, end_date])
			inside_pkg = [d for d in stay_dates if getdate(pkg.start_date) <= getdate(d) <= getdate(pkg.end_date)]
			outside_pkg = [d for d in stay_dates if not (getdate(pkg.start_date) <= getdate(d) <= getdate(pkg.end_date))]

			# Sort outside_pkg by proximity to package window
			def _dist(d):
				dt = getdate(d)
				if dt < getdate(pkg.start_date):
					return (getdate(pkg.start_date) - dt).days
				return (dt - getdate(pkg.end_date)).days
			outside_pkg.sort(key=_dist)

			if len(inside_pkg) >= pkg_nights:
				pkg_dates_set = set(inside_pkg[:pkg_nights])
			else:
				needed = pkg_nights - len(inside_pkg)
				pkg_dates_set = set(inside_pkg + outside_pkg[:needed])

			package_daily = (pkg_base_rate / Decimal(pkg_nights)).quantize(Decimal("0.01"))
			fixed_extra = _dec(getattr(pkg, "extra_night_price", 0))
			pct_raw = getattr(pkg, "extra_night_percent", None)
			pct_extra = float(pct_raw) if (pct_raw is not None and pct_raw != "") else 100.0

			if fixed_extra > 0:
				extra_night_rate = fixed_extra
			else:
				extra_night_rate = (package_daily * Decimal(str(pct_extra)) / Decimal(100)).quantize(Decimal("0.01"))

			base_per_night = package_daily
			accum = Decimal(0)
			pkg_count = len(pkg_dates_set)
			pkg_i = 0

			for d in stay_dates:
				if d in pkg_dates_set:
					pkg_i += 1
					rate = (pkg_base_rate - accum) if pkg_i == pkg_count else base_per_night
					accum += rate
					label = pkg.package_name
				else:
					rate = extra_night_rate
					label = f"{pkg.package_name} (Diária Adicional)"

				unpriced = unpriced or (d if rate <= 0 else None)
				rate, gst = room_net_rate(property, rt, rate, night_over_cap)
				if night_over_cap:
					net = over_capacity_net(property, night_over_cap, gst)
					over_cap += net
					over_cap_tax += net * gst / Decimal(100)

				nightly.append({
					"date": str(d),
					"rate": float(rate),
					"gst_rate": float(gst),
					"demand_premium_pct": 0,
					"package": label,
					"occupancy": 0
				})
				room_total += rate
				room_tax += rate * gst / Decimal(100)
	else:
		# a day-use stay bills one "night" on the check-in date
		for i in range(max(nights, 1)):
			date = add_days(check_in_date, i)
			rate = season_adjust(
				property, date,
				occupancy_rate(rt, pa, pc, date,
				               allow_small_group=small_ok),
				room_type, adults=pa, children=pc
			)
			# demand pricing: when the house fills past a hurdle tier, the
			# premium applies and the tier's floor holds - decided here, in
			# code, never by the caller
			if str(date) not in occ_cache:
				occ_cache[str(date)] = forecast_occupancy(
					property, date, exclude=exclude_reservation)
			rate, tier = demand_adjust(property, room_type, date, rate,
			                           occupancy=occ_cache[str(date)])
			if agreed_rate:
				# a rate the desk agreed replaces the card and the premium
				rate, tier = _dec(agreed_rate), None
			hand = typed.get(str(date))
			if hand is not None:
				# a night the desk priced: replaces the card, the season and
				# any demand premium. In a tax-inclusive property the typed
				# figure is gross, and the slab / back-out below read it the
				# way they read the card.
				rate, tier = hand, None
			unpriced = unpriced or (date if rate <= 0 else None)
			if los_pct:
				off = rate * (Decimal(1) - los_pct / Decimal(100))
				# never below the owner's floor or the hurdle tier's minimum for
				# this night (a rate already under them is not raised by them)
				rail = rail_for_day(rails, room_type,
				                    getdate(date).strftime("%a").lower())
				floor = max(_dec(rail.floor_price) if rail else Decimal(0),
				            _dec(tier["min_rate"]) if tier else Decimal(0))
				floor = min(rate, floor)
				off = max(off, floor)
				net_off, _gst_off = room_net_rate(property, rt, off, night_over_cap)
				# what a displayed amount is worth before tax (and levy) on this night
				share = net_off / off if (inclusive or levy_inside) and off else Decimal(1)
				saved = rate - off
				los_saved += saved * share
				los_floor += floor * share
				rate = off
			# The agreed amount for extra beds counts toward the slab even though
			# it bills as its own line: GST reads what the unit fetches for the
			# day, not the occupancy its rate card started from. A room at 7,000
			# with 2,000 of extra beds is a 9,000 night, so 18%, not 5%.
			# the configured price is what the guest is shown: back the levy
			# and / or the tax out of it to get the taxable room rate
			rate, gst = room_net_rate(property, rt, rate, night_over_cap)
			if night_over_cap:
				net = over_capacity_net(property, night_over_cap, gst)
				over_cap += net
				over_cap_tax += net * gst / Decimal(100)
			nightly.append({"date": str(date), "rate": float(rate),
			                "gst_rate": float(gst),
			                "demand_premium_pct": tier["premium_pct"] if tier else 0,
			                "occupancy": occ_cache[str(date)],
			                **({"hand_set": True, "typed_price": float(hand)}
			                   if hand is not None else {})})
			room_total += rate
			room_tax += rate * gst / Decimal(100)

	# Hourly / block day-use: replace the one nightly rate with hours/blocks
	# from the planned slot. Overnight stays and Nightly day-use plans are
	# untouched. An agreed desk rate still wins.
	if day_use and not agreed_rate:
		from kamra.day_use import quote_day_use_amount
		# Gross nightly (before tax back-out) as the Full-day overstay stand-in.
		nightly_gross = room_displayed_rate(
			property, room_total, nightly[0]["gst_rate"] if nightly else 0)
		day_use_meta = quote_day_use_amount(
			property, rate_plan, check_in_time, check_out_time, nightly_gross)
		if day_use_meta:
			gross = _dec(day_use_meta["amount"])
			rate, gst = room_net_rate(property, rt, gross, night_over_cap)
			nightly[0] = {
				"date": str(check_in_date), "rate": float(rate),
				"gst_rate": float(gst),
				"demand_premium_pct": 0,
				"occupancy": occ_cache.get(str(check_in_date), 0),
				"billing_basis": day_use_meta["billing_basis"],
				"units": day_use_meta["units"],
				"unit_rate": float(
					rate / _dec(day_use_meta["units"])
					if day_use_meta["units"] else rate),
				"hours": day_use_meta["hours"],
			}
			room_total = rate
			room_tax = rate * gst / Decimal(100)
			# Hourly/block plans own the room total; nightly modifiers do not
			# stack on top (Absolute would wipe the hour math).
			rate_plan_applied = True
		else:
			rate_plan_applied = False
	else:
		rate_plan_applied = False

	# an hourly day use and a plan with its own total do not read the nights' price
	if (unpriced and require_price and not day_use_meta
			and not (rate_plan and frappe.db.get_value("Rate Plan", rate_plan, "modifier_type") == "Absolute")):
		refuse_night_without_price(rt, unpriced)

	if rate_plan and not agreed_rate and not rate_plan_applied:
		old_room_total = room_total
		room_total = max(apply_rate_plan(rate_plan, room_total), los_floor)
		if old_room_total:
			room_tax *= room_total / old_room_total
			los_saved *= room_total / old_room_total

	from kamra.folio import _fnb_gst
	FNB_GST = _fnb_gst(property)

	billable_nights = max(nights, 1)
	meal_total = Decimal(0)
	if meal_plan:
		mp = frappe.get_doc("Meal Plan", meal_plan)
		meal_total = billable_nights * meal_night_net(property, mp, adults, children)
	meal_tax = meal_total * _dec(FNB_GST) / Decimal(100)

	subtotal = room_total + meal_total

	discount = Decimal(0)
	voucher_name = None
	if voucher_code:
		v = validate_voucher(property, voucher_code, max(nights, 1),
		                     check_limits=check_voucher_limits,
		                     check_nights=check_voucher_nights)
		voucher_name = v.name
		if v.discount_type == "Percent":
			discount = subtotal * _dec(v.value) / Decimal(100)
		else:
			value = _dec(v.value)
			if voucher_amount is not None:
				value = min(value, max(Decimal(0), _dec(voucher_amount)))
			discount = min(value, subtotal)
		# ponytail: the floor guard covers long-stay stays only; a voucher
		# or rate plan alone keeps its old behaviour
		discount = min(discount, max(Decimal(0), subtotal - los_floor))

	taxable = subtotal - discount
	# discount reduces tax proportionally across the blended rate
	gross_tax = room_tax + meal_tax
	tax = gross_tax * (taxable / subtotal) if subtotal else Decimal(0)

	# Cleaning fee (ADR-008): separate line; taxable at room GST when enabled.
	prop = frappe.get_cached_doc("Property", property)
	cleaning = _dec(prop.get("cleaning_fee") or 0)
	cleaning_tax = Decimal(0)
	if cleaning > 0:
		# Use the stay's average room GST as the cleaning tax rate.
		avg_gst = (room_tax / room_total * Decimal(100)) if room_total else Decimal(0)
		if cint(prop.get("cleaning_fee_taxable") if prop.get("cleaning_fee_taxable") is not None else 1):
			if inclusive:
				cleaning = cleaning / (Decimal(1) + avg_gst / Decimal(100))
			cleaning_tax = cleaning * avg_gst / Decimal(100)
		tax += cleaning_tax
		total_base = taxable + cleaning
	else:
		total_base = taxable

	# The extra beds bill as their own line rather than buried in the room
	# rate: the guest is told what the house costs and what the extra beds
	# cost, and the desk agreed the second number separately. A rate plan or
	# a discount does not touch it - it is a figure a person agreed.
	if over_cap > 0:
		tax += over_cap_tax
		total_base += over_cap

	# Pets: their own line, taxed at the stay's room GST like the cleaning
	# fee. A voucher discounts the stay, not the pet charge.
	pets = max(0, cint(pets))
	pet_fee = pet_charge_amount(prop, pets, billable_nights)
	pet_tax = Decimal(0)
	if pet_fee > 0:
		avg_gst = (room_tax / room_total * Decimal(100)) if room_total else Decimal(0)
		if inclusive:
			pet_fee = pet_fee / (Decimal(1) + avg_gst / Decimal(100))
		pet_tax = pet_fee * avg_gst / Decimal(100)
		tax += pet_tax
		total_base += pet_fee

	# Room levy (municipality fee, city / tourism tax): a % of the room rate
	# net of discount, posted per night as its own folio line
	# - or a fixed amount per person or per room night (city tax), which a
	# discount does not touch
	levy_pct = _dec(prop.get("room_levy_percent") or 0) if levy_is_percent(prop) else Decimal(0)
	levy = levy_tax = Decimal(0)
	if levy_pct > 0 and room_total and not levy_exempt:
		room_net = room_total * (taxable / subtotal) if subtotal else room_total
		levy = room_net * levy_pct / Decimal(100)
	elif room_total:
		levy = fixed_levy_night(
			prop, adults, children, levy_exempt, room_type, levy_free_children
		) * fixed_levy_nights(prop, billable_nights)
	if levy:
		if cint(prop.get("room_levy_taxable") if prop.get("room_levy_taxable") is not None else 1):
			avg_gst = room_tax / room_total * Decimal(100)
			levy_tax = levy * avg_gst / Decimal(100)
		tax += levy_tax
		total_base += levy

	total = total_base + tax
	effective_pct = float(tax / total_base * 100) if total_base else 0

	deposit_required = float(prop.get("security_deposit_amount") or 0)

	room_label = "Room nights"
	if day_use_meta:
		room_label = day_use_meta.get("description") or "Day use"
	line_items = [
		{
			"component": "accommodation",
			"description": room_label,
			"amount": float(room_total),
			"tax_amount": float(room_tax * (taxable / subtotal) if subtotal else 0),
			"tax_rate": float(room_tax / room_total * 100) if room_total else 0,
			"is_tax_inclusive": bool(inclusive),
			"nights_applied": billable_nights,
		},
	]
	if los_saved > 0:
		# already inside the room nights above: shown, not subtracted again
		line_items[0]["description"] = (
			f"Room nights, long stay {float(los_pct):g}% off")
		line_items[0]["long_stay_discount"] = round(float(los_saved), 2)
	if meal_total:
		line_items.append({
			"component": "meal_plan",
			"description": "Meal plan",
			"amount": float(meal_total),
			"tax_amount": float(meal_tax * (taxable / subtotal) if subtotal else 0),
			"nights_applied": billable_nights,
		})
	if over_cap > 0:
		line_items.append({
			"component": "over_capacity",
			"description": "Extra guests by arrangement",
			"amount": float(over_cap),
			"tax_amount": float(over_cap_tax),
			"tax_rate": float(over_cap_tax / over_cap * 100) if over_cap else 0,
			"is_tax_inclusive": bool(inclusive),
			"nights_applied": billable_nights,
		})
	if cleaning > 0:
		line_items.append({
			"component": "cleaning_fee",
			"description": "Cleaning fee",
			"amount": float(cleaning),
			"tax_amount": float(cleaning_tax),
			"nights_applied": 0,
		})
	if pet_fee > 0:
		line_items.append({
			"component": "pet_charge",
			"description": f"Pets × {pets}",
			"amount": float(pet_fee),
			"tax_amount": float(pet_tax),
			"nights_applied": billable_nights
				if prop.get("pet_charge_basis") == "Per night" else 0,
		})
	if levy:
		line_items.append({
			"component": "room_levy",
			"description": prop.get("room_levy_label") or "Room levy",
			"amount": float(levy),
			"tax_amount": float(levy_tax),
			"nights_applied": billable_nights if levy_is_percent(prop)
				else fixed_levy_nights(prop, billable_nights),
		})
	if discount:
		line_items.append({
			"component": "promotion",
			"description": "Discount",
			"amount": -float(discount),
			"tax_amount": 0.0,
			"nights_applied": billable_nights,
		})

	adv_pct, adv_season = advance_percent(property, stay_rules)

	from frappe.utils import now_datetime
	out = {
		"nights": nights,
		"day_use": day_use,
		"nightly": nightly,
		"room_total": float(room_total),
		"meal_total": float(meal_total),
		"cleaning_fee": float(cleaning),
		"over_capacity_total": float(over_cap),
		"pets": pets,
		"pet_charge": float(pet_fee),
		"room_levy": float(levy),
		"discount": float(discount),
		"voucher": voucher_name,
		# the long-stay discount already taken off the room nights
		"long_stay": {"rule": los.name, "min_nights": int(los.min_nights),
		              "percent": float(los_pct),
		              "amount": round(float(los_saved), 2)}
		if los_saved > 0 else None,
		# what the booking should secure in advance: the % its dates ask
		# for (a season's advance %, else the property's usual deposit %)
		"advance": {"percent": adv_pct, "season": adv_season,
		            "amount": advance_amount(property, float(total), adv_pct)},
		"package": {
			"name": pkg.name,
			"package_name": pkg.package_name,
			"package_nights": pkg_nights,
			"extra_night_percent": pct_extra if "pct_extra" in locals() else float(getattr(pkg, "extra_night_percent", 0) or 100),
			"extra_night_price": float(extra_night_rate if "extra_night_rate" in locals() else (getattr(pkg, "extra_night_price", 0) or 0)),
			"inclusions": pkg.inclusions or "",
			"flyer_image": pkg.flyer_image or None,
			"ota_strategy": pkg.ota_strategy,
			"ota_daily_rate": float(pkg.ota_daily_rate or 0)
		} if pkg else None,
		"rate_plan": rate_plan or None,
		"amount_before_tax": float(total_base),
		"tax_percent": round(effective_pct, 2),
		"tax_amount": float(tax),
		"amount_after_tax": float(total),
		"line_items": line_items,
		"totals": {
			"subtotal": float(subtotal + cleaning + pet_fee + levy),
			"discount": float(discount),
			"tax": float(tax),
			"total": float(total),
			"deposit_required": deposit_required,
		},
		"currency": prop.get("currency") or default_currency(pack_for(property)),
		"quote_version": 1,
		# the party the room nights were priced for: the full room while a
		# smaller room is free (HR-483), else the party itself
		"priced_guests": int(pa or 0) + int(pc or 0),
		# the date rules this stay runs into, so a booking page or an agent
		# can say why a stay needs two nights or full payment
		"stay_rules": {k: stay_rules[k] for k in (
			"minimum_nights", "season", "non_refundable", "full_payment",
			"is_holiday", "holiday", "advance_percent", "advance_season",
			"minimum_rule", "max_stay", "closed_to_arrival",
			"closed_to_departure", "stop_sell")},
		"is_holiday": stay_rules["is_holiday"],
		"quoted_at": str(now_datetime()),
	}
	if day_use_meta:
		out["day_use_billing"] = {
			"billing_basis": day_use_meta["billing_basis"],
			"units": day_use_meta["units"],
			"hours": day_use_meta["hours"],
			"unit_rate": day_use_meta["unit_rate"],
			"full_day": bool(day_use_meta.get("full_day")),
			"description": day_use_meta.get("description"),
		}
	return out
