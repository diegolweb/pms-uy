"""Seeing the rate: what a room costs on a date, and why.

Kamra prices a night in layers, all in code (kamra/pricing.py):

  BAR            the room type's base price for the guests (best available
                 rate, before anything else moves it)
  + season       a Season that covers the date (percent, amount or absolute)
  + demand       a Hurdle Rate tier when the house fills past a threshold
  = the night's rate
  + rate plan    a Rate Plan then scales the whole stay (corporate, package)
  - voucher      a Discount Voucher comes off the stay

This module only *explains* those layers for the screens (the rate calendar
and the booking dialog). It never decides a price: the numbers come from the
same pricing functions the quote uses, so what is shown is what is charged."""

from __future__ import annotations

import frappe
from frappe import _
from frappe.utils import add_days, cint, date_diff, getdate

from kamra.authz import assert_property_access, require_perm
from kamra.stay_length import assert_stay_length

RATE_ROLES = ("Front Desk", "Revenue Manager", "Hotel Admin", "Kamra Agent")


def _season_label(s) -> dict:
	unit = {"Percent": "%", "Amount": "", "Absolute": ""}.get(s.adjustment_type, "")
	sign = "+" if (s.adjustment_type != "Absolute" and float(s.adjustment_value or 0) >= 0) else ""
	text = (f"{sign}{float(s.adjustment_value):g}{unit}" if s.adjustment_type != "Absolute"
	        else f"set to {float(s.adjustment_value):g}")
	return {"name": s.name, "label": s.season_name, "change": text,
	        "type": s.adjustment_type, "value": float(s.adjustment_value or 0),
	        "applies_to": s.room_type or None}


def explain_night(property: str, rt, date, adults: int = 2, children: int = 0,
                  occupancy: float | None = None, small_ok: bool = True) -> dict:
	"""One night, layer by layer. `rt` is the Room Type document."""
	from kamra.pricing import (_dec, demand_adjust, forecast_occupancy, occupancy_rate,
	                           package_covering_date, season_stack, season_stack_rate,
	                           seasons_between)
	bar = occupancy_rate(rt, adults, children, date, allow_small_group=small_ok)
	stack = season_stack(seasons_between(property, date, date), date, rt.name)
	season = stack[0] if stack else None
	# from the one that sets the night to the one on top, with the price after each
	steps = [{**_season_label(s), "price": float(_dec(season_stack_rate(
		stack[i:], date, bar, rt, adults=adults, children=children)))}
		for i, s in reversed(list(enumerate(stack)))]
	after_season = season_stack_rate(stack, date, bar, rt, adults=adults, children=children)
	occ = forecast_occupancy(property, date) if occupancy is None else occupancy
	final, tier = demand_adjust(property, rt.name, date, after_season, occupancy=occ)
	pkg = package_covering_date(property, date, rt.name)
	return {
		"date": str(date),
		"bar": float(_dec(bar)),
		"season": _season_label(season) if season else None,
		"seasons": steps,
		"package": {
			"name": pkg.name,
			"label": pkg.package_name,
			"flyer_image": pkg.flyer_image or None,
			"ota_strategy": pkg.ota_strategy,
			"ota_rate": float(pkg.ota_daily_rate or 0),
			"package_nights": int(getattr(pkg, "package_nights", None) or getattr(pkg, "minimum_nights", None) or 1),
			"min_nights": int(getattr(pkg, "package_nights", None) or getattr(pkg, "minimum_nights", None) or 1),
			"extra_night_percent": float(getattr(pkg, "extra_night_percent", 0) or 100),
			"extra_night_price": float(getattr(pkg, "extra_night_price", 0) or 0),
		} if pkg else None,
		"after_season": float(_dec(after_season)),
		"demand": ({"premium_pct": tier["premium_pct"], "min_rate": tier["min_rate"],
		            "from_occupancy": tier["occupancy_from"]} if tier else None),
		"occupancy": occ,
		"rate": float(_dec(final)),
	}


def _stay_rules(property: str, room_type: str, start, end) -> list[dict]:
	"""What limits a stay of this room type between two dates: the two kinds of
	stay restriction and the seasons' minimum nights, the rules a quote obeys.
	`says` is what the calendar shows of each."""
	from kamra.channel_restrictions import restriction_rows
	out = [{"start": r.date_from, "end": r.date_to, "days": r.days_of_week, "says": {
		"name": r.note or _("Stay restriction"), "rate_plan": r.rate_plan or None,
		"min_nights": max(int(r.min_stay_arrival or 0), int(r.min_stay_through or 0)),
		"max_nights": int(r.max_stay or 0), "closed_to_arrival": bool(r.closed_to_arrival),
		"closed_to_departure": bool(r.closed_to_departure), "stop_sell": bool(r.stop_sell)}}
		for r in restriction_rows(property, start, end, room_type) if not r.disabled]
	for s in frappe.get_all(
			"Season", filters={"property": property, "disabled": 0, "minimum_nights": (">", 1),
			                   "start_date": ("<=", end), "end_date": (">=", start),
			                   "room_type": ("in", [room_type, "", None])},
			fields=["season_name", "start_date", "end_date", "days_of_week", "minimum_nights"]):
		out.append({"start": s.start_date, "end": s.end_date, "days": s.days_of_week, "says": {
			"name": s.season_name, "rate_plan": None, "min_nights": int(s.minimum_nights),
			"max_nights": 0, "closed_to_arrival": False, "closed_to_departure": False,
			"stop_sell": False}})
	return out


def _on(rule: dict, date) -> bool:
	from kamra.pricing import days_cover
	day = getdate(date)
	return (getdate(rule["start"]) <= day <= getdate(rule["end"])
	        and days_cover(rule["days"], day.strftime("%a").lower()))


@frappe.whitelist()
@require_perm("Rate Plan", "view_rates")
def rate_calendar(property: str, from_date: str | None = None, days: int = 14,
                  adults: int = 2, children: int = 0):
	"""Every room type's rate for each of the next `days` dates, with what
	moved it. A room type's own days are read with the same functions the
	quote uses; nothing here sets a price."""
	assert_property_access(property)
	from kamra.pricing import (
		_dec,
		forecast_occupancy,
		occupancy_rate,
		rates_include_levy,
		rates_include_tax,
		small_group_allows_stay,
	)
	from kamra.public_api import ROOM_TYPE_ORDER
	from kamra.seasons import priced_by_person
	start = getdate(from_date) if from_date else getdate(frappe.utils.nowdate())
	days = max(1, min(int(days or 14), 31))
	dates = [add_days(start, i) for i in range(days)]
	occ = {str(d): forecast_occupancy(property, d) for d in dates}
	rows = []
	for rt in frappe.get_all("Room Type", filters={"property": property, "disabled": 0},
	                         pluck="name", order_by=ROOM_TYPE_ORDER):
		doc = frappe.get_doc("Room Type", rt)
		rules = _stay_rules(property, rt, dates[0], dates[-1])
		# where more guests pay more, the price of each party above the base too
		base = int(doc.base_occupancy or 2)
		parties = (range(max(base, int(adults)) + 1, int(doc.adults_capacity) + 1)
		           if priced_by_person(doc) else ())
		nights = []
		for d in dates:
			small_ok = small_group_allows_stay(doc, d, add_days(d, 1))
			night = explain_night(property, doc, d, int(adults), int(children),
			                      occupancy=occ[str(d)], small_ok=small_ok)
			night["others"] = [{"adults": n, "rate": explain_night(
				property, doc, d, n, int(children), occupancy=occ[str(d)], small_ok=small_ok)["rate"]}
				for n in parties]
			# everything that limits a stay on this date, every plan (#530); blank plan = all
			night["restrictions"] = [r["says"] for r in rules if _on(r, d)]
			nights.append(night)
		rows.append({"room_type": doc.name, "code": doc.room_type_code,
		             "name": doc.room_type_name, "base_price": float(doc.base_price or 0),
		             "base_others": [float(_dec(occupancy_rate(doc, n, 0))) for n in parties],
		             "nights": nights})
	return {"from": str(start), "days": days, "tax_inclusive": bool(rates_include_tax(property)),
	        "levy_inclusive": bool(rates_include_levy(property)),
	        "adults": int(adults), "room_types": rows}


@frappe.whitelist()
@require_perm("Rate Plan", "view_rates")
def rate_options(property: str, room_type: str, check_in_date: str, check_out_date: str,
                 adults: int = 2, children: int = 0, meal_plan: str | None = None,
                 voucher_code: str | None = None, short_stay: int = 0,
                 booked_via: str | None = None, arriving: int = 0):
	"""For the booking dialog: this stay night by night (BAR, season,
	demand), the whole stay under each active rate plan against the plain
	rate, and what the voucher would do. Each total is a real quote.
	full_price: why a party smaller than the room pays it whole - the guests it
	is priced for and the smaller room type still left - or None.
	short_stay, booked_via, arriving: as in get_quote."""
	assert_property_access(property)
	from kamra.pricing import arriving_now
	with arriving_now(property, check_in_date, arriving):
		return _rate_options(property, room_type, check_in_date, check_out_date, adults, children,
		                     meal_plan, voucher_code, short_stay, booked_via)


def _rate_options(property, room_type, check_in_date, check_out_date, adults, children, meal_plan,
                  voucher_code, short_stay, booked_via):
	from kamra.pricing import priced_party_why, quote, small_group_allows_stay, validate_voucher
	rt = frappe.get_doc("Room Type", room_type)
	if rt.property != property:
		frappe.throw(_("That room type is not at this property."))
	assert_stay_length(check_in_date, check_out_date)
	nights = date_diff(check_out_date, check_in_date)
	if nights < 0:
		frappe.throw(_("Check-out cannot be before check-in."))
	short = bool(cint(short_stay))
	small_ok = small_group_allows_stay(rt, check_in_date, check_out_date)
	# each night at the party the stay is priced for, as quote() below prices
	# it: the full room while a smaller room is free (HR-483)
	smaller_rule = not (booked_via or "").strip()
	pa, pc, smaller = priced_party_why(
		property, rt, int(adults), int(children), check_in_date, check_out_date,
		short_stay=short) if smaller_rule else (int(adults), int(children), None)
	night_rows = [explain_night(property, rt, add_days(check_in_date, i), pa, pc,
	                            small_ok=small_ok) for i in range(max(nights, 1))]

	def total(rate_plan=None, voucher=None):
		q = quote(property, room_type, check_in_date, check_out_date, int(adults), int(children),
		          meal_plan or None, rate_plan, voucher, check_voucher_limits=False,
		          check_restrictions=False, short_stay=short, smaller_room_rule=smaller_rule)
		return {"room_total": q["room_total"], "amount_after_tax": q["amount_after_tax"],
		        "discount": q.get("discount", 0)}

	from kamra.pricing import stay_restriction_error
	plain = total()
	plain["restriction"] = stay_restriction_error(property, room_type, None,
	                                              check_in_date, check_out_date, short)
	plans = []
	for rp in frappe.get_all("Rate Plan", filters={"property": property, "disabled": 0},
	                         fields=["name", "rate_plan_name", "code", "modifier_type",
	                                 "modifier_value", "is_default"], order_by="rate_plan_name"):
		t = total(rp.name)
		plans.append({
			"name": rp.name, "label": rp.rate_plan_name, "code": rp.code,
			"modifier": f"{rp.modifier_type} {float(rp.modifier_value or 0):g}",
			"room_total": t["room_total"], "amount_after_tax": t["amount_after_tax"],
			"vs_plain": round(t["room_total"] - plain["room_total"], 2),
			# a plan whose stay restrictions this stay breaks: the booking refuses it
			"restriction": stay_restriction_error(property, room_type, rp.name,
			                                      check_in_date, check_out_date, short),
		})
	voucher = None
	if (voucher_code or "").strip():
		code = voucher_code.strip().upper()
		try:
			v = validate_voucher(property, code, max(nights, 1))
			t = total(None, code)
			voucher = {"code": code, "valid": True, "discount": t["discount"],
			           "kind": v.discount_type, "value": float(v.value or 0)}
		except frappe.ValidationError as e:
			voucher = {"code": code, "valid": False, "reason": str(e)}
	from kamra.pricing import rates_include_levy, rates_include_tax
	return {"nights": night_rows, "plain": plain, "plans": plans, "voucher": voucher,
	        "full_price": {
	        	"room_type": rt.room_type_name, "guests": pa,
	        	"smaller": frappe.get_cached_value("Room Type", smaller, "room_type_name"),
	        } if smaller else None,
	        # the basis of every nightly figure above (and of a typed night price)
	        "tax_inclusive": bool(rates_include_tax(property)),
	        "levy_inclusive": bool(rates_include_levy(property))}
