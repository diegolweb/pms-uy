"""Whitelisted API for the Kamra front-desk UI.

Every endpoint here is also, by design, an agent tool: the same governed
surface serves the React console today and the MCP layer next.
"""

import json
import math
from contextlib import contextmanager, nullcontext
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

import frappe
from frappe import _
from frappe.rate_limiter import rate_limit
from frappe.utils import add_days, cint, flt, formatdate, get_datetime, getdate, now_datetime, nowdate

from kamra.authz import act_as, assert_property_access, require_it_admin, require_perm, require_roles
from kamra.day_use import hhmm
from kamra.install import AGENT_EMAIL
from kamra.lost_race import LOST, NOTHING_BOOKED, asked_property, folio_property, property_of, retry_lost_race, stay_property
from kamra.over_paid import bell_if_over
from kamra.panel_language import kept_lang, kept_language
from kamra.reads import reads_only
from kamra.reservation_state import EXPECTED_STATUSES, LIVE_STATUSES, UNSECURED_STATUSES, _paid_on_bills
from kamra.stay_length import assert_stay_length

# The apps a property actually runs. The launcher and the sidebar read
# this so a serviced-apartment operator never sees an empty restaurant.
ALL_MODULES = ("front-desk", "housekeeping", "operations", "fnb", "events",
               "revenue", "finance", "booking-engine", "admin")


def running_modules(property: str) -> list:
	"""Which parts of Kamra this property runs: the ones it picked, else all
	of them but the ones its country pack leaves off (MODULES_OFF)."""
	from kamra.localization import pack_for
	raw = frappe.db.get_value("Property", property, "enabled_modules")
	picked = [m.strip() for m in (raw or "").split(",") if m.strip()]
	return picked or [m for m in ALL_MODULES if m not in getattr(pack_for(property), "MODULES_OFF", ())]


@frappe.whitelist()
@require_perm("Property", "view_modules")
def enabled_modules(property: str) -> list:
	"""Which parts of Kamra this property runs (running_modules)."""
	return running_modules(property)


@frappe.whitelist(methods=["POST"])
@require_perm("Property", "configure")
def set_enabled_modules(property: str, modules) -> dict:
	"""Turn parts of the product on or off for one property."""
	if isinstance(modules, str):
		modules = [m.strip() for m in modules.split(",")]
	unknown = [m for m in modules if m and m not in ALL_MODULES]
	if unknown:
		frappe.throw(_("Unknown module(s): {0}").format(", ".join(unknown)))
	# Front desk is the product. Admin holds Settings, Rooms and Room
	# Types - switch it off and you lose the only screen that could switch
	# it back on, and the ability to add a room at all. Neither is optional.
	picked = sorted({m for m in modules if m} | {"front-desk", "admin"})
	frappe.db.set_value("Property", property, "enabled_modules",
	                    ",".join(picked))
	return {"ok": True, "modules": picked}


@frappe.whitelist(allow_guest=True, methods=["GET"])
def csrf_token():
	"""The session's current CSRF token. An open tab asks for it when its
	page-load token went stale because someone signed in or out in another
	tab (Frappe rotates the token on login). None for a guest. A GET, like
	the boot page that already carries the token, and readable only by the
	same origin."""
	if frappe.session.user == "Guest":
		return None
	return frappe.sessions.get_csrf_token()


@frappe.whitelist(allow_guest=True)
def whoami():
	"""Current user + roles - drives which modules the UI shows.

	allow_guest so the SPA's initial "am I logged in?" probe returns
	{user: "Guest"} cleanly instead of a 403 in the console.
	"""
	user = frappe.session.user
	out = {
		"user": user,
		"full_name": frappe.db.get_value("User", user, "full_name") or user,
		"roles": frappe.get_roles(user),
	}
	if user != "Guest":
		out["can"] = my_permissions()
	return out


def my_permissions() -> dict:
	"""{doctype: [permission types]} the signed-in user holds on Kamra's
	doctypes - Frappe's role permissions, as Role Permission Manager has
	them. The SPA draws apps (Property: app_*), menus and buttons from it."""
	from frappe.permissions import get_role_permissions
	out = {}
	for dt in frappe.get_all("DocType", filters={"module": "Kamra", "istable": 0}, pluck="name"):
		perms = get_role_permissions(frappe.get_meta(dt))
		held = sorted(k for k, v in perms.items()
		              if v == 1 and k not in ("has_if_owner_enabled", "if_owner"))
		if held:
			out[dt] = held
	return out


@frappe.whitelist()
@require_it_admin
def developer_info():
	"""REST base URL + whether the current user already has an API key.

	Drives the on-site Developers page. The secret itself is never returned
	here - Frappe stores it hashed; it's only shown once, at generation time.
	"""
	user = frappe.session.user
	return {
		"user": user,
		"has_key": bool(frappe.db.get_value("User", user, "api_key")),
		"base_url": frappe.utils.get_url(),
	}


@frappe.whitelist(methods=["POST"])
@require_it_admin
def generate_api_key():
	"""Generate (or rotate) the current user's REST API key + secret.

	Self-service: acts only on the signed-in user, so any authenticated staff
	member can mint a key scoped to their own roles. The secret is returned
	once here and stored hashed thereafter.
	"""
	user = frappe.session.user
	if user == "Guest":
		frappe.throw(_("Sign in to generate an API key."))
	doc = frappe.get_doc("User", user)
	api_secret = frappe.generate_hash(length=15)
	if not doc.api_key:
		doc.api_key = frappe.generate_hash(length=15)
	doc.api_secret = api_secret
	doc.save(ignore_permissions=True)
	frappe.db.commit()  # nosemgrep: frappe-manual-commit -- persists the completed operation before returning to an external/public caller; reviewed as intentional
	return {"api_key": doc.api_key, "api_secret": api_secret}


# What a public upload may be called. /files/ is served inline from the PMS
# origin by extension, so an .html or .SVG name would run script there.
_IMAGE_EXTS = frozenset(("jpg", "jpeg", "png", "webp", "gif", "heic", "heif"))
_VIDEO_EXTS = frozenset(("mp4", "mov", "webm", "m4v", "3gp", "avi"))


def _check_upload_ext(filename: str | None, allowed: frozenset) -> None:
	import os
	ext = os.path.splitext(filename or "")[1].lstrip(".").lower()
	if ext not in allowed:
		frappe.throw(_("This file type can't be uploaded. Use one of: {0}.")
		             .format(", ".join(sorted(allowed))))


@frappe.whitelist()
@require_perm("Property", "upload_images")
def upload_room_image():
	"""Uploads an image file for room types / properties to public files."""
	req = getattr(frappe.local, "request", None)
	files = getattr(req, "files", {}) if req else {}
	if "file" not in files:
		frappe.throw(_("No file uploaded."))
	file = files["file"]
	filename = file.filename
	_check_upload_ext(filename, _IMAGE_EXTS)
	content = file.stream.read()

	from frappe.utils.file_manager import save_file
	saved = save_file(filename, content, None, None, is_private=0)
	return {"file_url": saved.file_url}


def _assert_within_guardrails(guardrails, room_type, rate: float,
                              start_date, end_date, property: str | None = None) -> list:
	"""Refuse a rate that breaks the owner's rails on any day in the range,
	and return the rails that were actually applied.

	Rails can be scoped to days of the week, so a property can hold a hard
	weekend floor while still allowing a midweek discount. The most specific
	rail wins for each day: room-type + days, then room-type, then
	property-wide + days, then property-wide.
	"""
	applied: list = []
	if not guardrails:
		return applied
	from frappe.utils import add_days, date_diff

	from kamra.localization import money_text
	from kamra.pricing import rail_for_day

	span = min(int(date_diff(end_date, start_date)) + 1, 92)
	checked: set = set()
	for i in range(span):
		day = add_days(start_date, i)
		day_abbr = getdate(day).strftime("%a").lower()
		if day_abbr in checked:
			continue  # the rails repeat weekly; one check per weekday is enough
		checked.add(day_abbr)
		rail = rail_for_day(guardrails, room_type, day_abbr)
		if not rail:
			continue
		if rail.name not in applied:
			applied.append(rail.name)
		scope = " " + _("on {0}").format(_(day_abbr.title())) if rail.days_of_week else ""
		if rate < float(rail.floor_price):
			frappe.throw(
				_("Blocked by guardrail {0}: {1} is below the floor of {2}{3}.").format(
					rail.name, money_text(property, rate), money_text(property, rail.floor_price), scope)
			)
		if rate > float(rail.ceiling_price):
			frappe.throw(
				_("Blocked by guardrail {0}: {1} is above the ceiling of {2}{3}.").format(
					rail.name, money_text(property, rate), money_text(property, rail.ceiling_price), scope)
			)
	return applied


@frappe.whitelist()
@require_perm("Rate Plan", "set_rates")
def set_room_rate(property: str, room_type: str, start_date: str,
                  end_date: str, rate: float, reason: str = "",
                  agent: str | None = None, days_of_week: list | str | None = None):
	"""Set the nightly rate for a room type over a date range - bounded by
	the owner's Rate Guardrails (PRD FR-30). This is the Revenue Agent's
	write tool: it can never price outside the rails.

	Guardrails still clamp the rate; the change is recorded in the action log.
	"""
	from kamra.booking_refs import resolve_room_type
	room_type = resolve_room_type(property, room_type)
	rate = float(rate)

	guardrails = frappe.get_all(
		"Rate Guardrail",
		filters={"property": property, "disabled": 0,
		         "room_type": ("in", [room_type, "", None])},
		fields=["name", "room_type", "floor_price", "ceiling_price",
		        "days_of_week"],
	)
	rails_applied = _assert_within_guardrails(guardrails, room_type, rate,
	                                          start_date, end_date, property)

	# the hurdle is the DYNAMIC floor: when demand tiers are active for any
	# date in range, a manual rate can't undercut the minimum sell rate
	from frappe.utils import add_days, date_diff

	# Validate hurdle rates for each day in range
	from kamra.localization import money_text
	from kamra.pricing import demand_tier
	for i in range(min(int(date_diff(end_date, start_date)) + 1, 92)):
		day = add_days(start_date, i)
		tier = demand_tier(property, room_type, day)
		if tier and tier["min_rate"] and rate < tier["min_rate"]:
			frappe.throw(
				_("Blocked by the hurdle rate: occupancy for {0} is {1}%, so the minimum sell rate is "
				  "{2} - {3} undercuts it.").format(
					day, f"{tier['occupancy']:.0f}", money_text(property, round(tier["min_rate"])),
					money_text(property, round(rate)))
			)

	from frappe.utils import date_diff

	season_name_suffix = f" {days_of_week}" if days_of_week else ""
	days_str = ",".join(days_of_week) if isinstance(days_of_week, list) else days_of_week

	from kamra.seasons import extra_person_in_force, free_priority
	span = frappe._dict(property=property, room_type=room_type, start_date=start_date,
	                    end_date=end_date)
	season = frappe.get_doc({
		"doctype": "Season",
		"property": property,
		"season_name": f"Rate set {room_type.split('-')[-1]} {start_date}→{end_date}{season_name_suffix}",
		# scope it to the room type the caller priced - a blank room_type
		# would set this rate for every room type in the house
		"room_type": room_type,
		"start_date": start_date,
		"end_date": end_date,
		"adjustment_type": "Absolute",
		"adjustment_value": rate,
		# the rate is the room's at its base occupancy: the extra person keeps
		# paying what they pay today
		**extra_person_in_force(property, room_type, start_date),
		"priority": max(100, free_priority(span)),
		"days_of_week": days_str
	})
	# require_roles already gated the caller; Kamra Agent (owner path via
	# act_as) has no Season DocPerm
	season.insert(ignore_permissions=True)
	from kamra.localization import money_text
	from kamra.savings import log_action
	log_action("set_room_rate", "Season", season.name, property,
	           minutes_saved=6, rationale=reason or (
	               f"Set {room_type.split('-')[-1]} rate "
	               f"{money_text(property, round(rate))} "
	               f"for {start_date}→{end_date}"))
	from kamra.webhooks import emit_rate_overridden
	emit_rate_overridden(property, {
		"scope": "room_type", "season": season.name, "room_type": room_type,
		"rate": rate, "start_date": str(start_date), "end_date": str(end_date),
		"days_of_week": days_str or None, "reason": (reason or "").strip() or None})
	return {
		"season": season.name, "rate": rate,
		"guardrail_checked": rails_applied[0] if rails_applied else None,
		"guardrails_checked": rails_applied,
	}


@frappe.whitelist()
@require_perm("Rate Plan", "configure")
def owner_briefing(property: str, date: str | None = None):
	"""Deterministic numbers for the owner's morning briefing (PRD FR-70).
	An LLM turns this into prose; it never invents the figures."""
	from frappe.utils import getdate

	date = date or nowdate()
	yesterday = add_days(date, -1)

	rooms_total = frappe.db.count("Room", {"property": property})
	occupied = frappe.db.count(
		"Reservation", {"property": property, "status": "Checked In"}
	)
	arrivals = frappe.db.count(
		"Reservation",
		{"property": property, "status": "Confirmed", "check_in_date": date},
	)
	departures = frappe.db.count(
		"Reservation",
		{"property": property, "status": "Checked In", "check_out_date": date},
	)

	# yesterday's room revenue + rooms sold from posted folio charges
	from kamra.folio import STANDS_ON_ITS_DATE
	rev, rooms_sold = frappe.db.sql(
		"""
		SELECT COALESCE(SUM(fc.amount), 0),
		       COUNT(DISTINCT CASE WHEN fc.charge_type = 'Room' AND """ + STANDS_ON_ITS_DATE + """
		                           THEN f.name END)
		FROM `tabFolio Charge` fc
		JOIN `tabFolio` f ON fc.parent = f.name
		WHERE f.property = %(property)s
		  AND fc.posting_date = %(date)s
		  AND fc.charge_type IN ('Room', 'Meal Plan', 'Rate Adjustment')
		""",
		{"property": property, "date": yesterday},
	)[0]
	room_revenue = float(rev or 0)
	rooms_sold = int(rooms_sold or 0)

	occupancy_pct = round(occupied / rooms_total * 100, 1) if rooms_total else 0
	adr = round(room_revenue / rooms_sold, 0) if rooms_sold else 0
	revpar = round(room_revenue / rooms_total, 0) if rooms_total else 0

	open_tickets = frappe.get_all(
		"Service Ticket",
		filters={"property": property,
		         "status": ("in", ["Open", "In Progress"])},
		fields=["name", "subject", "priority", "due_by"],
	)

	minutes = frappe.db.sql(
		"""
		SELECT COALESCE(SUM(minutes_saved), 0) FROM `tabAgent Action Log`
		WHERE property = %(property)s AND DATE(creation) = %(date)s
		""",
		{"property": property, "date": yesterday},
	)[0][0]

	audit = frappe.db.get_value(
		"Night Audit Run", {"property": property, "business_date": yesterday,
		                    "status": ("!=", "Draft")},
		["name", "room_charges_posted", "no_shows_flagged"], as_dict=True,
	)

	next_7 = availability_calendar(property, date, 7)
	pickup = [
		{"date": c["date"],
		 "rooms_available": sum(
			 rt["cells"][i]["available"] for rt in next_7["room_types"]
		 )}
		for i, c in enumerate(next_7["room_types"][0]["cells"])
	] if next_7["room_types"] else []

	return {
		"date": str(getdate(date)),
		"occupancy_pct": occupancy_pct,
		"rooms_occupied": occupied,
		"rooms_total": rooms_total,
		"arrivals_today": arrivals,
		"departures_today": departures,
		"yesterday": {
			"room_revenue": room_revenue, "adr": adr, "revpar": revpar,
			"night_audit": audit,
			"agent_minutes_saved": float(minutes or 0),
		},
		"open_tickets": open_tickets,
		"next_7_days_availability": pickup,
	}


def _apply_country_defaults(p: dict):
	"""The country picks the pack; the pack knows the currency and clock.
	Explicit values from the caller always win."""
	country = (p.get("country") or "").strip()
	if not country:
		return
	p["country"] = country
	from kamra.localization import pack_for_country
	pack = pack_for_country(country)
	cur = p.get("currency") or getattr(pack, "DEFAULT_CURRENCY", None)
	if cur and frappe.db.exists("Currency", cur):
		p["currency"] = cur
		frappe.db.set_value("Currency", cur, "enabled", 1)
	elif p.get("currency"):
		frappe.throw(_("Unknown currency {0}.").format(p["currency"]))
	if not p.get("timezone") and getattr(pack, "DEFAULT_TIMEZONE", None):
		p["timezone"] = pack.DEFAULT_TIMEZONE
	# a flat-VAT pack's rate seeds the property rate, which otherwise
	# defaults to India's 18 (packs that read gst_rate_low then see their own)
	if p.get("gst_rate_low") in (None, "") and getattr(pack, "DEFAULT_VAT", None):
		p["gst_rate_low"] = float(pack.DEFAULT_VAT)
	# the levy's name follows the country; its % is the operator's to set
	if not p.get("room_levy_label") and getattr(pack, "ROOM_LEVY_LABEL", None):
		p["room_levy_label"] = pack.ROOM_LEVY_LABEL


def default_floor(room_number: str) -> str:
	"""Best-guess floor for a room the wizard creates without one.

	Hotel numbering puts the floor before the last two digits (101 -> 1,
	1205 -> 12). Floor 0 and anything that isn't hotel numbering (1, G01,
	"Room 3", "Villa A") is a small place's ground floor.
	"""
	n = str(room_number or "").strip()
	if n.isdigit() and len(n) >= 3 and int(n[:-2]):
		return str(int(n[:-2]))
	return "Ground"


@frappe.whitelist()
def setup_property(payload):
	"""One-call property onboarding - the wizard's submit button and the
	migration agent's tool. payload = {property:{property_name, city,
	gstin?, phone?, ...}, room_types:[{code,name,base_price,adults?,
	extra_adult_price?,tax_percent?}], rooms:[{room_type_code,
	numbers:["101","102"]}], meal_plans:[{code,label?,price_per_adult}]}"""
	if isinstance(payload, str):
		payload = json.loads(payload)
	frappe.only_for(("System Manager", "Hotel Admin"))

	p = payload["property"]
	from kamra.property_presets import apply_kind_defaults, skip_meal_plans
	apply_kind_defaults(p)
	_apply_country_defaults(p)
	# Inventory topology: rooms (hotel / multi-unit) or whole_property (entire place).
	topology = (payload.get("inventory_topology") or "rooms").strip()
	if topology not in ("rooms", "whole_property"):
		frappe.throw(_("Unknown inventory_topology '{0}'").format(topology))

	if frappe.db.exists("Property", p["property_name"]):
		frappe.throw(_("Property '{0}' already exists.").format(p["property_name"]))

	prop = frappe.get_doc({"doctype": "Property", **p})
	prop.insert()
	# property scope is enforced: a creator pinned to their first property
	# must not lose sight of the one they just added
	from kamra.authz import restricted_properties
	if restricted_properties() is not None:
		frappe.get_doc({
			"doctype": "User Permission", "user": frappe.session.user,
			"allow": "Property", "for_value": prop.name,
			"apply_to_all_doctypes": 1,
		}).insert(ignore_permissions=True)
	try:
		from kamra.property_presets import KIND_STR, normalize_kind
		from kamra.turnover import ensure_default_profile
		ensure_default_profile(
			prop.name,
			str_defaults=normalize_kind(prop.property_kind) == KIND_STR,
		)
	except Exception:
		frappe.log_error(title="Turnover Profile ensure after setup_property",
		                 message=frappe.get_traceback(with_context=False))

	# What the owner switched on (guided setup). Empty keeps the default:
	# every module, exactly as before.
	picked_modules = payload.get("modules")
	if picked_modules:
		unknown = [m for m in picked_modules if m not in ALL_MODULES]
		if unknown:
			frappe.throw(_("Unknown module(s): {0}").format(", ".join(unknown)))
		prop.db_set("enabled_modules", ",".join(
			sorted(set(picked_modules) | {"front-desk", "admin"})))
	wants = [w for w in (payload.get("wants") or []) if w in ("channel-manager", "whatsapp")]
	if wants:
		prop.db_set("setup_wants", ",".join(wants))
	pos_made = {}
	if payload.get("pos"):
		from kamra.onboarding import create_pos_setup
		pos_made = create_pos_setup(prop.name, payload["pos"])

	rt_by_code = {}
	weekends_created = 0
	for rt in payload.get("room_types", []):
		# Entire-place listings use Villa so the SIU backfill creates a
		# whole_property sellable unit (ADR-001 / ADR-002).
		category = rt.get("room_category", "Private")
		if topology == "whole_property":
			category = "Villa"
		doc = frappe.get_doc({
			"doctype": "Room Type",
			"property": prop.name,
			"room_type_code": rt["code"],
			"room_type_name": rt["name"],
			"base_price": rt["base_price"],
			"base_occupancy": rt.get("base_occupancy", 2),
			"extra_adult_price": rt.get("extra_adult_price", 0),
			"adults_capacity": rt.get("adults", 2),
			"children_capacity": rt.get("children", 1),
			"room_category": category,
			"air_conditioning": rt.get("air_conditioning", ""),
			"free_child_age": rt.get("free_child_age", 0),
			# unset = the country pack's standard rate, not an Indian slab
			"tax_percent": rt.get("tax_percent"),
		})
		doc.insert()
		rt_by_code[rt["code"]] = doc.name

		# Auto-create a Season for weekend (Fri+Sat) pricing if provided
		weekend_price = rt.get("weekend_price")
		if weekend_price and float(weekend_price) > 0:
			import datetime
			year_end = str(datetime.date.today().replace(year=datetime.date.today().year + 2))
			frappe.get_doc({
				"doctype": "Season",
				"property": prop.name,
				"season_name": f"{rt['name']} Weekend",
				"room_type": doc.name,
				"start_date": str(datetime.date.today()),
				"end_date": year_end,
				"adjustment_type": "Absolute",
				"adjustment_value": float(weekend_price),
				# the extra person pays at the weekend what the room type says
				"priced_by_occupancy": 1,
				"extra_adult_price": float(rt.get("extra_adult_price") or 0),
				"days_of_week": "fri, sat",
				"priority": 100,
			}).insert()
			weekends_created += 1

	rooms_created = 0
	for spec in payload.get("rooms", []):
		rt_name = rt_by_code.get(spec["room_type_code"])
		if not rt_name:
			frappe.throw(_("Unknown room type code {0}").format(spec["room_type_code"]))
		for num in spec["numbers"]:
			num = str(num).strip()
			frappe.get_doc({
				"doctype": "Room", "property": prop.name,
				"room_number": num, "room_type": rt_name,
				# the Today room board groups by floor - never leave it blank
				"floor": str(spec.get("floor") or "").strip() or default_floor(num),
			}).insert()
			rooms_created += 1

	# Entire-place with no physical rooms: still create a whole_property SIU
	# via Room Type Villa sync / backfill.
	meal_plans_created = 0
	if not skip_meal_plans(prop.property_kind):
		for mp in payload.get("meal_plans", []):
			frappe.get_doc({
				"doctype": "Meal Plan", "property": prop.name,
				"code": mp["code"], "label": mp.get("label"),
				"price_per_adult": mp.get("price_per_adult", 0),
				"price_per_child": mp.get("price_per_child", 0),
				"is_default": mp.get("is_default", 0),
			}).insert()
			meal_plans_created += 1

	from kamra.savings import log_action
	log_action("setup_property", "Property", prop.name, prop.name,
	           minutes_saved=45,
	           rationale=f"Onboarded {prop.name} ({prop.property_kind}): "
	                     f"{len(rt_by_code)} room types, {rooms_created} rooms",
	           channel="API")
	# Ensure Sellable Units exist for the new inventory (ADR-001).
	siu_stats = {}
	try:
		from kamra.siu.units import backfill_property
		siu_stats = backfill_property(prop.name)
	except Exception:
		frappe.log_error(title="Sellable Unit backfill after setup_property",
		                 message=frappe.get_traceback(with_context=False))
	return {"property": prop.name, "room_types": len(rt_by_code),
	        "rooms": rooms_created,
	        "meal_plans": meal_plans_created,
	        "property_kind": prop.property_kind,
	        "inventory_topology": topology,
	        "pos": pos_made,
	        "sellable_units": siu_stats}



@frappe.whitelist()
def import_bookings(property: str, bookings):
	"""Bulk booking import - the switch-over tool. Each row: {guest_name,
	phone?, room_type_code, check_in, check_out, adults?, children?,
	amount_after_tax?, channel?, status?}. Rows with a fixed amount keep
	it (auto_price off); others are priced by the engine."""
	if isinstance(bookings, str):
		bookings = json.loads(bookings)
	frappe.only_for(("System Manager", "Hotel Admin"))
	from kamra.authz import assert_property_access
	assert_property_access(property)

	created, errors = [], []
	for i, row in enumerate(bookings):
		try:
			rt = frappe.db.get_value(
				"Room Type",
				{"property": property, "room_type_code": row["room_type_code"]},
			)
			if not rt:
				raise frappe.ValidationError(
					f"unknown room type code {row['room_type_code']}")
			guest = _find_or_create_guest(row["guest_name"], row.get("phone"),
			                              property, where="an import")
			doc = frappe.get_doc({
				"doctype": "Reservation",
				"property": property,
				"guest": guest,
				"room_type": rt,
				"check_in_date": row["check_in"],
				"check_out_date": row["check_out"],
				"adults": row.get("adults", 2),
				"children": row.get("children", 0),
				"source": "PMS",
				"channel": row.get("channel"),
				"auto_price": 0 if row.get("amount_after_tax") else 1,
			})
			if row.get("amount_after_tax"):
				doc.amount_after_tax = row["amount_after_tax"]
			doc.insert()
			if row.get("status") in ("Checked In", "Cancelled"):
				doc.status = row["status"]
				doc.save()
			created.append(doc.name)
		except Exception as e:
			errors.append({"row": i + 1,
			               "guest": row.get("guest_name"),
			               "error": str(e)[:160]})

	from kamra.savings import log_action
	log_action("import_bookings", "Property", property, property,
	           minutes_saved=2 * len(created),
	           rationale=f"Imported {len(created)} bookings "
	                     f"({len(errors)} skipped)",
	           channel="API")
	return {"created": len(created), "reservations": created[:50],
	        "errors": errors}


def _pack_tax_id_label(prop) -> str:
	from kamra.localization import pack_for
	return pack_for(prop.name).locale(prop).get("tax_id_label") or "Tax ID"


def _pack_tax_label(property: str) -> str:
	from kamra.localization import pack_for
	prop = frappe.get_cached_doc("Property", property)
	return pack_for(property).locale(prop).get("tax_label") or "Tax"


def _stay_money(res):
	"""The GRC's money line: what the stay owes and what's been taken -
	advances and held deposits called out separately."""
	folio = frappe.db.get_value(
		"Folio", {"reservation": res.name, "folio_type": "Guest"},
		["name", "grand_total", "payments_total", "balance"], as_dict=True)
	if not folio:
		return None
	rows = frappe.get_all(
		"Folio Payment", filters={"parent": folio.name},
		fields=["payment_kind", "amount"])
	def ksum(kind):
		return sum(float(r.amount or 0) for r in rows
		           if (r.payment_kind or "Payment") == kind)
	return {
		"folio": folio.name,
		"grand_total": float(folio.grand_total or 0),
		"paid_total": float(folio.payments_total or 0),
		"balance": float(folio.balance or 0),
		"advance": ksum("Advance"),
		"deposit_held": ksum("Security Deposit") + ksum("Refund"),
		"refunded": -ksum("Refund"),
	}


@frappe.whitelist()
@require_perm("Reservation", "handle_stays")
def registration_card(reservation: str):
	"""Everything the printed GRC (guest registration card) needs, and the language of
	the guest who signs it."""
	from kamra.channel_manager import printable_requests
	from kamra.channel_payments import paid_at_booking
	from kamra.checkin import _records
	from kamra.guest_card import copies, for_printing, look, signed
	from kamra.guest_contact import _language
	from kamra.id_documents import documents_on_file
	res = frappe.get_doc("Reservation", reservation)
	guest = frappe.get_doc("Guest", res.guest)
	prop = frappe.get_doc("Property", res.property)
	look(res)
	card = for_printing(res)
	is_signed = signed(res, card)  # what was signed before the guest's own card was on it leaves the line empty
	from kamra.guest_documents import _sharing
	# the ID kept on this booking is this guest's; the one of a profile another room shares may be the other's
	id_file = None if res.get("id_document") and _sharing(res) else guest.get("id_file")
	return {
		"language": _language(res, prop.get("booking_language")),
		"property": {
			"property_name": prop.property_name,
			"logo_url": prop.get("logo_url"),
			"address": ", ".join(filter(None, [  # nosemgrep: frappe-no-functional-code -- filter(None, ...) drops empty address parts; equivalent to a comprehension
				prop.address_line, prop.city, prop.state, prop.pincode])),
			"gstin": prop.gstin, "phone": prop.phone, "email": prop.email,
			"tax_id_label": _pack_tax_id_label(prop),
			# the card falls back to these and keeps five characters, so a
			# 09:00 standard time has to be "09:00", not "9:00:"
			"checkin_time": hhmm(prop.checkin_time) or "",
			"checkout_time": hhmm(prop.checkout_time) or "",
		},
		"money": _stay_money(res),
		"readiness": {
			"id_on_file": bool(guest.get("id_file") or guest.get("id_number") or res.get("id_document")),
			"address_on_file": bool(guest.get("address_proof_file")),
			"occupants": len(res.get("occupants") or []),
			"pax": int(res.adults or 0) + int(res.children or 0),
			"precheckin_status": res.get("precheckin_status") or "Not sent",
			"signed": is_signed,
		},
		"signature": res.get("precheckin_signature") if is_signed else None,
		# the card of their own the guest paid with, declared above the signature (kamra.guest_card)
		"guest_card": card,
		# signed on the desk's screen at check-in (kamra.checkin.sign_registration_card), not online
		"signed_at_desk": (_records(res).get("registration_card") or {}).get("method") == "screen",
		"copy": copies(res, card),
		"tax_label": _pack_tax_label(res.property),
		"reservation": {
			"room_id": res.room,
			"room_number": frappe.db.get_value("Room", res.room, "room_number")
			               if res.room else None,
			"room_type_name": frappe.db.get_value(
				"Room Type", res.room_type, "room_type_name")
			                  if res.room_type else None,
			"actual_check_in": str(res.actual_check_in) if res.get("actual_check_in") else None,
			"actual_check_out": str(res.actual_check_out) if res.get("actual_check_out") else None,
			"name": res.name, "status": res.status,
			"room": (res.room or "").split("-")[-1],
			"room_type": res.room_type.split("-")[-1],
			"check_in_date": str(res.check_in_date),
			"check_out_date": str(res.check_out_date),
			# the times agreed for this booking; the card falls back to the
			# property's standard times when none were set
			"planned_check_in_time": hhmm(res.planned_check_in_time)
			                         if res.get("planned_check_in_time") else None,
			"planned_check_out_time": hhmm(res.planned_check_out_time)
			                          if res.get("planned_check_out_time") else None,
			"nights": res.nights, "adults": res.adults,
			"children": res.children, "is_day_use": res.get("is_day_use"),
			"rate_total": float(res.amount_after_tax or 0),
			# what the platform collected stands for it, as on the reservations list
			"advance_paid": paid_at_booking(res),
			"company": res.get("company"),
			"booked_by_name": res.get("booked_by_name"),
			"source": res.source, "channel": res.get("channel"), "eta": res.get("eta"),
			"special_requests": printable_requests(res),
			"precheckin_status": res.get("precheckin_status"),
		},
		"guest": {
			"full_name": guest.full_name, "phone": guest.phone,
			"email": guest.email, "nationality": guest.nationality,
			"id_type": guest.id_type, "id_number": guest.id_number,
			"id_file": id_file,
			"address_proof_file": guest.get("address_proof_file"),
			"guest_id": guest.name,
			"address": ", ".join(filter(None, [  # nosemgrep: frappe-no-functional-code -- filter(None, ...) drops empty address parts; equivalent to a comprehension
				guest.get("address_line"), guest.get("city")])),
		},
		"occupants": [
			{"row": o.name, "full_name": o.full_name, "age": o.age or None,
			 "guest_stated_age": o.get("guest_stated_age") or None,
			 "gender": o.gender, "nationality": o.nationality,
			 "id_type": o.id_type, "id_number": o.id_number,
			 "phone": o.phone, "id_file": o.get("id_file"),
			 "arrived_at": _dt(o.get("arrived_at")), "left_at": _dt(o.get("left_at"))}
			for o in (res.get("occupants") or [])
		],
		"documents": documents_on_file(res),
	}


@frappe.whitelist()
@require_perm("Cashier Session", "view_cash_summary")
def cash_summary(property: str, date: str | None = None,
                 to_date: str | None = None):
	"""What was collected on a business date (or date..to_date), per payment
	mode: kamra.cashier.cash_summary_v2."""
	from kamra.cashier import cash_summary_v2
	return cash_summary_v2(property, date, to_date)


_DEPOSIT_STATUSES = ("Confirmed", "Pending Payment", "Held")
# a booking whose dates the desk can change (amend_stay)
AMENDABLE_STATUSES = ("Confirmed", "Pending Payment", "Checked In")


def _confirm_status(res):
	"""Held / Pending Payment → Confirmed: money has secured the booking. The
	money is in, so a room that is not free any more never refuses it: the
	booking is confirmed without a number and the desk is told."""
	if res.status not in ("Pending Payment", "Held"):
		return
	from kamra.kamra.doctype.reservation.reservation import InventoryRefused

	def confirm():
		res.status = "Confirmed"
		res.hold_expires_on = None
		res.save(ignore_permissions=True)

	roomless = False
	frappe.flags.kamra_status_transition = True
	frappe.db.savepoint("confirm_paid")
	try:
		try:
			confirm()
		except InventoryRefused:
			frappe.db.rollback(save_point="confirm_paid")
			frappe.clear_last_message()
			roomless = True
			res.reload()
			res.room = None
			res.flags.kamra_oversell = True
			confirm()
	finally:
		frappe.flags.kamra_status_transition = False
		res.flags.kamra_oversell = False
	res.reload()
	if roomless:
		from kamra.channel_manager import _tell_desk
		_tell_desk(res, lambda: _("This booking is paid and its room is no longer free on its dates: it is "
		                          "confirmed without a room number. Assign it another."))


def _booking_values(res, fields: tuple) -> frappe._dict:
	"""The booking's `fields`, from `res` when it carries them, else from
	the database in one read: callers may pass a partial row (an itinerary
	leg, a forecast's arrivals)."""
	vals = frappe._dict({f: res.get(f) for f in fields})
	missing = [f for f in fields if isinstance(res, dict) and f not in res]
	if missing and res.get("name"):
		vals.update(frappe.db.get_value("Reservation", res.name, missing,
		                                as_dict=True) or {})
	return vals


def _snapshot_stay_rules(snap) -> dict:
	"""The stay rules (seasons, full-payment dates) a booking's dates ran
	into when it was priced, from its quote snapshot - so a later change
	to a season never re-bills it. {} when unpriced or unreadable."""
	if not snap:
		return {}
	try:
		return (json.loads(snap) if isinstance(snap, str) else snap
		        ).get("stay_rules") or {}
	except (ValueError, TypeError, AttributeError):
		return {}  # unreadable snapshot: as if unpriced


def _share_percent(amount: float, total: float) -> float:
	return round(100 * amount / total, 2) if total > 0 else 0.0


def _deposit_terms(res, total: float) -> tuple[float, float]:
	"""(pct, expected): the advance this booking should be secured with,
	on the booking page's policy (public_api._advance_terms).

	- Booked on the public page: the advance it was booked with (its
	  `advance_due`, snapshotted with its `payment_policy` by
	  public_api.book), whatever the property's terms say since.
	- Booked at the desk on a property in "First night": what the page
	  asks for these dates - one night (the total over its nights) outside
	  a season, the season's advance % inside one, the whole stay on
	  full-payment dates.
	- Otherwise the advance % its dates asked for (pricing.advance_percent):
	  the season's, else the property's deposit %.

	`pct` is the share of the total the figure is: the season's % when a
	season set it, else the figure over the total (a third, for one night
	of three)."""
	b = _booking_values(res, ("source", "payment_policy", "advance_due",
	                          "nights", "check_in_date", "check_out_date",
	                          "quote_snapshot"))
	from kamra.pricing import advance_amount
	if b.source == "Website" and b.payment_policy:
		# in the currency's advance decimals, as public_api.book kept it
		expected = advance_amount(res.property, float(b.advance_due or 0))
		return _share_percent(expected, total), expected
	rules = _snapshot_stay_rules(b.quote_snapshot)
	mode = frappe.get_cached_value("Property", res.property,
	                               "booking_payment_mode")
	if mode == "First night":
		from frappe.utils import date_diff

		from kamra.public_api import _advance_terms

		nights = cint(b.nights) or (
			max(date_diff(b.check_out_date, b.check_in_date), 0)
			if b.check_in_date and b.check_out_date else 0)
		expected, _policy = _advance_terms(
			frappe._dict(name=res.property, booking_payment_mode=mode),
			total, rules, nights)
		pct = float(rules.get("advance_percent") or 0)
		if rules.get("full_payment") or pct <= 0:
			pct = _share_percent(expected, total)
		return pct, expected
	from kamra.pricing import advance_percent

	pct, _season = advance_percent(res.property, rules)
	return pct, advance_amount(res.property, total, pct)


def _deposit_state(res) -> dict:
	"""What the booking should have secured it with (the advance its
	booking policy asks for, see _deposit_terms), what has come in before
	arrival, and any link already out with the guest.

	What has come in is what its guest bill holds, refunds taken off: the
	figure the reservation's money block, the Today board and check-out use
	(_stay_balances). advance_paid alone misses a payment taken as a Payment
	and loses a refund given against one, so the box asked again for money
	already paid. What the bill holds for its extras does not secure the
	room. What the stay's company takes on credit is not asked of its guest.

	A booking the platform collects has no advance to secure it: what is asked is
	all that is left to pay at the hotel, the tax of the guest's document and the
	extras, as its page says (channel_payments.left_to_take_here)."""
	from kamra.channel_payments import PLATFORM, VIRTUAL_CARD, _card_fee, _owed_here, left_to_take_here, platform_keeps
	from kamra.folio import beyond_total, company_takes
	from kamra.pricing import advance_amount
	total = float(res.amount_after_tax or 0)
	if res.get("name"):  # a caller's row has not all that beyond_total reads
		total += beyond_total(res if res.get("doctype") == "Reservation" else frappe.get_doc("Reservation", res.name))
	pct, expected = _deposit_terms(res, total)
	platform = res.get("ota_collect") == PLATFORM
	if platform:
		# the platform collected the room (HR-380): nothing to secure here
		pct = expected = 0.0
	if expected > 0 and (company := company_takes(res.get("name"))):
		mine = max(0.0, advance_amount(res.property, total - company))
		if mine < expected:
			pct, expected = _share_percent(mine, total), mine
	paid = float(res.advance_paid or 0)
	toward = paid
	bill = _guest_folio_sums([res.name]).get(res.name) if res.get("name") else None
	if bill:
		from kamra.folio import extras_on_bills
		paid = advance_amount(res.property, float(bill.paid))  # in the currency's advance decimals
		toward = paid - extras_on_bills([res.name]).get(res.name, 0.0)
	if res.get("name") and res.status in _DEPOSIT_STATUSES and (
			res.get("ota_collect") == VIRTUAL_CARD or platform_keeps(res)):
		# the commission the platform keeps of it never comes; from the check-in on it is on the bill
		toward += _card_fee(frappe.get_doc("Reservation", res.name))
	due = max(0.0, advance_amount(res.property, expected - toward))
	if platform:
		doc = frappe.get_doc("Reservation", res.name) if res.get("name") else None
		expected, due = (_owed_here(doc), left_to_take_here(doc)) if doc else (0.0, 0.0)
	link = frappe.db.get_value(
		"Folio", {"reservation": res.name, "folio_type": "Guest"},
		["payment_link_url", "payment_link_amount"], as_dict=True) or {}
	return {
		"pct": pct, "expected": expected, "paid": paid,
		"due": due,
		"link_url": link.get("payment_link_url"),
		"link_amount": float(link.get("payment_link_amount") or 0) or None,
		# nothing of what the platform collects is left to take here: no advance is offered (HR-496)
		"can_take": res.status in _DEPOSIT_STATUSES and not (platform and due < 0.005),
	}


def _desk_deposit_state(res) -> dict:
	"""The advance box the desk is shown after an action on it: the same as
	the reservation's page (group_deposit.deposit_state), so a room whose
	group's bill pays it is not asked for its own advance again."""
	from kamra.group_deposit import deposit_state
	from kamra.guest_pays import with_guest_pays

	state = deposit_state(res)
	# in house its bill is worked out by posting and undoing it (_checkout_projection): not after an action that has already
	# written, or called the gateway. The booking's page, the only one that shows it then, reads it again (reservation_detail)
	return state if res.status == "Checked In" else with_guest_pays(res, state)


def _security_deposit_state(res) -> dict | None:
	try:
		from kamra.deposit import deposit_state
		return deposit_state(res)
	except Exception:
		from kamra.privacy import guest_traceback
		frappe.log_error(title="security deposit state failed", message=guest_traceback(res))
		return None


def _paid_with_key(key: str, *, reservation: str | None = None,
                   folio: str | None = None) -> str | None:
	"""The folio a payment with this idempotency key already landed on -
	scoped to one booking's folios, or to one folio."""
	return (frappe.db.sql(
		"""SELECT f.name FROM `tabFolio Payment` fp
		   JOIN `tabFolio` f ON f.name = fp.parent
		   WHERE fp.idempotency_key = %(key)s AND fp.parenttype = 'Folio'
		     AND (f.name = %(folio)s OR f.reservation = %(res)s) LIMIT 1""",
		{"key": key, "folio": folio or "", "res": reservation or ""})
		or [[None]])[0][0]


def _already_paid(key: str, amount, mode: str | None, currency: str | None = None, **where) -> str | None:
	"""_paid_with_key for a payment asked for again. With another amount, mode or currency it is not that payment: it is
	refused, saying what was recorded, instead of answering "already there" for money nobody recorded."""
	folio = _paid_with_key(key, **where)
	if not folio:
		return None
	was = frappe.db.get_value("Folio Payment", {"parent": folio, "parenttype": "Folio", "idempotency_key": key},
	                          ["amount", "fx_amount", "currency", "mode"], as_dict=True)
	from kamra.ledger import home_currency
	from kamra.localization import money_text
	prop = frappe.db.get_value("Folio", folio, "property")
	home = home_currency(prop)
	notes = lambda m: "Cash" if m == "Foreign Cash" else m
	taken = flt(was.fx_amount) or flt(was.amount)
	if abs(taken - flt(amount)) > 0.009 or notes(was.mode) != notes(mode) \
	   or (was.currency or home) != ((currency or "").strip().upper() or home):
		frappe.throw(_("A payment of {0} by {1} was already recorded here. To record another one, reload the page.").format(
			f"{was.currency} {taken:,.2f}" if flt(was.fx_amount) else money_text(prop, taken), _(was.mode)))
	return folio


def _deposit_reservation(reservation: str):
	res = frappe.get_doc("Reservation", reservation)
	from kamra.crs import assert_property_access
	assert_property_access(res.property)
	if res.status not in _DEPOSIT_STATUSES:
		frappe.throw(_("A deposit is taken before arrival - this booking is "
		               "{0}. Take in-house payments on the folio.").format(
			_(res.status, context="reservation status").lower()))
	return res


@frappe.whitelist(methods=["POST"])
@require_perm("Folio", "bill")
@retry_lost_race(turn=stay_property)
def record_advance(reservation: str, amount: float, mode: str = "Cash",
                   reference: str | None = None, pin: str | None = None,
                   idempotency_key: str | None = None,
                   card_network: str | None = None,
                   card_last4: str | None = None,
                   currency: str | None = None,
                   guest_card: int | str | None = None):
	"""Take a deposit / advance on a booking before arrival (#114). Opens
	the guest folio early so the money sits on the stay from day one and
	the balance at check-in is right; recorded through add_folio_payment,
	so the till, cashier PIN and ledger see it like any other payment.
	A Held / Pending Payment booking is confirmed by it. currency: as in
	add_folio_payment, `amount` is then the foreign money received.

	Pass idempotency_key (one per "Take advance" press): a retry with the
	same key returns the first result instead of posting again."""
	# one advance at a time per booking: the lock serializes a double
	# submit, so advance_paid and the key check below see the first post
	frappe.db.get_value("Reservation", reservation, "name", for_update=True)
	key = (idempotency_key or "").strip() or None
	if key:
		res = frappe.get_doc("Reservation", reservation)
		from kamra.crs import assert_property_access
		assert_property_access(res.property)
		folio = _already_paid(key, amount, mode, currency, reservation=res.name)
		if folio:
			return {"folio": folio, "status": res.status,
			        "deposit": _desk_deposit_state(res), "idempotent_replay": 1}
	res = _deposit_reservation(reservation)
	amount = float(amount or 0)
	if amount <= 0:
		frappe.throw(_("Enter the deposit amount."))
	from kamra.localization import pack_for, payment_modes
	modes = payment_modes(pack_for(res.property))
	if mode not in modes:
		frappe.throw(_("Pick a payment mode: {0}.").format(", ".join(modes)))
	from kamra.channel_payments import refuse_platform_money
	refuse_platform_money(res.name, amount, currency)
	# money guards before any write: a locked till refuses cleanly
	from kamra.authz import require_cashier_pin
	from kamra.cashier import require_open_session
	require_cashier_pin(res.property, pin)
	require_open_session(res.property)

	_confirm_status(res)
	from kamra.folio import open_folio
	folio = open_folio(res)
	posted = add_folio_payment(folio, mode, amount,
	                           reference=reference or f"deposit:{res.name}", pin=pin,
	                           kind="Advance", idempotency_key=key, currency=currency, guest_card=guest_card,
	                           card_network=card_network, card_last4=card_last4)
	if currency:
		amount = float(posted["received"])  # its value in the hotel's currency
	# read again: a group's main room may just have paid another's fee (kamra.group_money)
	frappe.db.set_value("Reservation", res.name, "advance_paid",
	                    float(frappe.db.get_value("Reservation", res.name, "advance_paid") or 0) + amount)
	res.reload()
	from kamra.savings import log_action
	log_action("record_advance", "Folio", folio, res.property,
	           rationale=f"{mode} deposit {amount:,.0f} on {res.name}")
	return {"folio": folio, "status": res.status,
	        "deposit": _desk_deposit_state(res)}


@frappe.whitelist(methods=["POST"])
@require_perm("Folio", "bill")
@retry_lost_race(asks_again=True)
def deposit_payment_link(reservation: str, amount: float | None = None):
	"""A payment link for the booking deposit - the deposit still due by
	default (on the booking page's policy: _deposit_terms), or any amount
	the desk agrees with the guest. Paid through the gateway, it posts to
	the folio as an Advance (settle_payment_link). A group's main room is
	asked for the advance of the rooms it pays (group_deposit.deposit_state)."""
	from kamra.group_deposit import deposit_state
	res = _deposit_reservation(reservation)
	amount = float(amount or 0) or deposit_state(res)["due"]
	if amount <= 0:
		frappe.throw(_("No deposit is due - enter the amount to request."))
	left = _left_for_a_link(res)
	_guest_link_amount(res.name, left, amount)
	_check_link_amount(res.property, left, amount)
	from kamra.folio import open_folio
	from kamra.guest_text import blocks, guest_date, guest_language, guest_money
	from kamra.payments import create_payment_link
	from kamra.settings import get_setting
	link = create_payment_link(open_folio(res), amount=amount,
	                           purpose="Booking deposit", guest_page=True)
	prop = frappe.get_cached_value("Property", res.property, "property_name")
	lang = guest_language(res)  # the guest reads it, not whoever pressed the button
	minutes = cint(get_setting(res.property, "desk_hold_minutes"))
	link["message"] = blocks(
		_("Hello, {0}:", lang=lang).format(res.guest_name),
		_("To secure your booking {ref} at {property} ({checkin} → {checkout}), please pay {amount} here:",
		  lang=lang).format(ref=res.name, property=prop, amount=guest_money(amount, link["currency"], lang),
		                    checkin=guest_date(res.check_in_date, lang), checkout=guest_date(res.check_out_date, lang)),
		link["url"],
		_("The link is valid for {0} hours.", lang=lang).format(minutes // 60) if minutes >= 60 else None)
	link["deposit"] = _desk_deposit_state(res)
	return link


@frappe.whitelist(methods=["POST"])
@require_perm("Security Deposit", "refund_deposit")
def simulate_payment_link(reservation: str):
	"""Test mode only: act as the gateway and mark the outstanding link
	paid - for demos and training, never on a live gateway."""
	res = frappe.get_doc("Reservation", reservation)
	from kamra.crs import assert_property_access
	assert_property_access(res.property)
	from kamra.payments import _settings, settle_payment_link
	if not _settings(res.property).test_mode:
		frappe.throw(_("Only available while the payment gateway is in test mode."))
	f = frappe.db.get_value(
		"Folio", {"reservation": res.name, "folio_type": "Guest"},
		["name", "payment_link_id", "payment_link_amount"], as_dict=True)
	if not f or not f.payment_link_id:
		frappe.throw(_("No payment link has been sent for this booking."))
	posted = settle_payment_link(f.name, f.payment_link_id,
	                             float(f.payment_link_amount or 0))
	res.reload()
	return {"posted": posted, "status": res.status,
	        "deposit": _desk_deposit_state(res)}


@frappe.whitelist()
@require_perm("Folio", "bill")
def security_deposit(reservation: str):
	"""The stay's refundable security (damage) deposit: policy amount, what
	is held, withheld and refunded, its history and which actions are open."""
	from kamra.deposit import _reservation, deposit_state
	return deposit_state(_reservation(reservation))


@frappe.whitelist(methods=["POST"])
@require_perm("Folio", "bill")
@retry_lost_race(turn=stay_property)
def collect_security_deposit(reservation: str, amount: float,
                             mode: str = "Cash", reference: str | None = None,
                             pin: str | None = None,
                             idempotency_key: str | None = None):
	"""Take a refundable security deposit (villas: the damage deposit). Lands
	on the guest folio as a Security Deposit payment and in the Deposit
	ledger - a liability held for the guest, never revenue. Cashier PIN and
	open till as for any payment.

	Pass idempotency_key (one per Collect press): a retry with the same key
	returns the first result instead of posting again."""
	from kamra.deposit import collect_deposit
	return collect_deposit(reservation, amount, mode=mode, reference=reference,
	                       pin=pin, idempotency_key=idempotency_key)


@frappe.whitelist(methods=["POST"])
@require_perm("Reservation", "handle_stays")
@retry_lost_race(turn=stay_property)
def waive_security_deposit(reservation: str, reason: str):
	"""Waive the property's security deposit for this stay (reason required).
	Refused once money has been taken - refund it instead."""
	from kamra.deposit import waive_deposit
	return waive_deposit(reservation, reason)


@frappe.whitelist(methods=["POST"])
@require_perm("Security Deposit", "refund_deposit")
@retry_lost_race(turn=stay_property)
def withhold_security_deposit(reservation: str, amount: float, reason: str,
                              evidence: str | None = None,
                              pin: str | None = None):
	"""Keep all or part of the held deposit against damage (reason required).
	The withheld part posts as a damage charge on the guest folio and moves
	from the Deposit ledger to the Guest ledger to pay it."""
	from kamra.deposit import withhold_deposit
	return withhold_deposit(reservation, amount, reason, evidence, pin=pin)


@frappe.whitelist(methods=["POST"])
@require_perm("Security Deposit", "refund_deposit")
@retry_lost_race(turn=stay_property)
def refund_security_deposit(reservation: str, amount: float | None = None,
                            mode: str | None = None, note: str | None = None,
                            pin: str | None = None):
	"""Refund what is still held (all of it by default) through the folio
	refund path - till, folio and a Deposit-ledger debit. Cashier PIN."""
	from kamra.deposit import refund_deposit
	return refund_deposit(reservation, amount, mode=mode, note=note, pin=pin)


@frappe.whitelist()
@require_perm("Reservation", "handle_stays")
@retry_lost_race(turn=stay_property)
def release_access_instructions(reservation: str, force: int = 0):
	from kamra.access import release_access
	return release_access(reservation, force=int(force or 0))


@frappe.whitelist()
@require_perm("Reservation", "handle_stays")
@retry_lost_race(turn=stay_property)
def confirm_pending_reservation(reservation: str):
	"""Mark Held / Pending Payment / Requested as Confirmed (host or payment)."""
	res = frappe.get_doc("Reservation", reservation)
	if res.status not in ("Held", "Pending Payment", "Requested", "Waitlist"):
		frappe.throw(_("Cannot confirm from status {0}.").format(
			_(res.status, context="reservation status")))
	frappe.flags.kamra_status_transition = True
	try:
		res.status = "Confirmed"
		res.hold_expires_on = None
		res.save(ignore_permissions=True)
	finally:
		frappe.flags.kamra_status_transition = False
	try:
		from kamra.deposit import ensure_deposit_for_reservation
		ensure_deposit_for_reservation(res)
	except Exception:
		from kamra.privacy import guest_traceback
		frappe.log_error(title="Security deposit ensure on confirm failed",
		                 message=guest_traceback(res))
	return {"reservation": res.name, "status": res.status}


def _bill_at_checkout(folio) -> dict | None:
	"""{"due", "credit"} the open bill of a guest in house will have at
	check-out, its nights still come one by one; of a group's room still to
	come, what of its credit is due back (_group_room_back), when that is less.
	What the desk took for the stay outside Kamra's bills (Caja Mayor) is paid
	here as on the booking's page and at check-out (paid_outside_shown,
	D-HR-172): of a stay to come, then, what is left after it, when its balance
	asks more. None for any other bill, whose balance says it."""
	from kamra.channel_payments import over_on_card, paid_outside_shown
	from kamra.payments import in_house_bill
	if folio.status == "Closed":
		return None
	if not in_house_bill(folio):
		due = round(max(0.0, flt(folio.balance)), 2)
		# a group's room still to come: what its bill has over beyond that, the group's other rooms pay with
		back = _group_room_back(folio)
		if back is not None and back < -flt(folio.balance) - 0.005:
			return {"due": _left_after_outside(folio, due), "credit": back}
		# paid in Caja before it came: its balance asks what is paid there, and a link for it is refused (67 #10)
		left = _left_after_outside(folio, due)
		return {"due": left, "credit": round(max(0.0, -flt(folio.balance)), 2)} if left < due - 0.005 else None
	name = folio.reservation
	over, due = over_on_card(frappe.db.get_value("Reservation", name, ["name", "status", "ota_collect"], as_dict=True),
	                         paid_outside_shown({name: _stay_balance(name)})[name])
	return {"due": round(max(0.0, due), 2), "credit": over or round(max(0.0, -due), 2)}


def _left_after_outside(folio, due: float) -> float:
	"""`due` of a stay's own bill, to come, less what the desk took for it outside Kamra's bills (Caja Mayor): what is
	left after it, the booking's page's and the one a link may ask (payments.most_a_link_may_charge)."""
	from kamra.channel_payments import paid_outside_now
	if due <= 0.005 or not folio.reservation or (folio.folio_type or "Guest") != "Guest":
		return due
	res = frappe.db.get_value("Reservation", folio.reservation, ["name", "status", "ota_collect", "group_booking",
	                                                             "property"], as_dict=True)
	got = paid_outside_now(res) if res else None
	return round(max(0.0, min(due, got["left"])), 2) if got else due


def _group_room_back(folio) -> float | None:
	"""What may go back from the own bill of a group's room still to come: what its card and «Hoy»
	say is due back (channel_payments.collection) - what was paid less what the group's rooms that
	stand still cost, its own too; with a group whose bill pays its rooms, what of that is over on
	this bill. None for any other bill: its balance and its payments say it (HR-547)."""
	if folio.status == "Closed" or (folio.folio_type or "Guest") != "Guest" or not folio.reservation:
		return None
	from kamra.channel_payments import _TO_COME, _with_held, collection
	group, status = frappe.db.get_value("Reservation", folio.reservation, ["group_booking", "status"])
	if not group or status not in _TO_COME:
		return None
	res = frappe.get_doc("Reservation", folio.reservation)
	money = _stay_balance(res.name)
	if money.get("unknown"):
		return None  # its bill could not be worked out now: its balance says it, as before
	if "over" in (held := _with_held({res.name: money})[res.name]):
		# what the check-out adds to it from Caja Mayor before it gives back (`at_check_out`, 68N-10c) is not on it yet
		back = sum(flt(x) for f, x in held["over"] if f in (folio.name, None)) - flt(held.get("at_check_out"))
	else:  # nothing told (None): nothing is due back
		back = flt((collection(res, money) or {}).get("refund"))
	# what they paid for a person who does not come, or of a tax taken off, goes back whether the platform's card is charged or not
	return round(max(back, flt(money.get("guest_back"))), 2)


def _refuse_over_the_group(folio, amount: float) -> None:
	"""A refund from the own bill of a group's room still to come gives back no more than is due
	back (_group_room_back): the rest pays for the group's rooms that stand, its own too (HR-547)."""
	back = _group_room_back(folio)
	if back is not None and flt(amount) > back + 0.005:
		from kamra.localization import money_text
		frappe.throw(_("Only {0} is due back to the guest: the rest pays for the rooms of the group "
		               "that are still booked.").format(money_text(folio.property, back)))


@frappe.whitelist()
@require_perm("Folio", "bill")
@retry_lost_race(asks_again=True)
def folio_payment_link(folio: str, amount: float | None = None):
	"""A payment link for the folio: its balance by default, or the amount
	the desk enters. A link still open on the folio is replaced by it."""
	from kamra.payments import create_payment_link, most_a_link_may_charge
	doc, amount = frappe.get_doc("Folio", folio), flt(amount)
	left = most_a_link_may_charge(doc)
	if doc.reservation and doc.folio_type == "Guest":
		amount = _guest_link_amount(doc.reservation, left, amount)
	if amount > 0:
		_check_link_amount(doc.property, left, amount)
	return create_payment_link(folio, amount=amount or None, guest_page=True)


def _guest_link_amount(reservation: str, due: float | None, amount: float) -> float:
	"""The amount of a link to the guest of a stay, whose bill has `due` left to
	pay. While the platform's virtual card still has its part to pay (card_due),
	the guest is asked for the rest at most (guest_part), which is the amount when
	none is given: they paid that part to the platform. Any other stay: as given, also one whose card the desk
	charged outside Kamra's bills (Caja Mayor, card_paid_outside): what is left is the guest's (HR-553e). What the
	guest's own money there («No») still has pays their part first, the card charged or not (guest_part, HR-553l)."""
	from kamra.channel_payments import VIRTUAL_CARD, card_due, card_paid_outside, guest_part, guests_outside_left
	res = frappe.db.get_value("Reservation", reservation, ["name", "property", "channel", "ota_collect", "status",
	                                                       "group_booking"], as_dict=True)
	card = card_due(reservation) if due is not None and res.ota_collect == VIRTUAL_CARD else 0.0
	# their money's exchange rate asked for if not at hand, as the check-out does: else, once it is no longer kept, the
	# link asked them again for all their part (HR-553n)
	if card <= 0.005 and due is not None and guests_outside_left(res, ask=True) > 0.005:
		own = guest_part(res, due)  # the card charged: what is left, less what their money in Caja still has
		if max(amount, 0.01) > own + 0.005:
			_check_link_amount(res.property, own, max(amount, 0.01))
		return amount if amount > 0 else own
	if card <= 0.005 or card_paid_outside(res):
		return amount
	own = guest_part(res, due)
	if max(amount, 0.01) > own + 0.005 and own < due - 0.005:
		from kamra.checkin import _symbol
		from kamra.localization import Amount, money_locale
		frappe.throw(_("The guest paid {0}. Charge {1}{2:,.2f} to the virtual card, not to the guest.").format(
			res.channel or _("The OTA"), _symbol(res.property), Amount(card, money_locale(res.property))))
	return amount if amount > 0 else own


def _left_for_a_link(res) -> float | None:
	"""What a link to the guest of a stay may ask now (stay_due), never what the
	desk took for it outside the bills (Caja Mayor), which is not asked again: what
	is left after it, as the booking's page says (channel_payments.paid_outside_now,
	D-HR-172). None when it cannot be told."""
	from kamra.channel_payments import paid_outside_now
	left = stay_due(res.name)
	if left is not None and (outside := paid_outside_now(res)):
		left = min(left, outside["left"])
	return left


def _check_link_amount(property: str, due: float | None, amount: float) -> None:
	"""A link is never sent for more than what is left to pay: the guest's page
	would refuse it."""
	if due is not None and amount > due + 0.005:
		from kamra.localization import money_text
		frappe.throw(_("Only {0} is left to pay on this booking.").format(money_text(property, due)))


@frappe.whitelist()
@require_perm("Folio", "view_folio")
def payment_links(reservation: str | None = None, folio: str | None = None) -> list[dict]:
	"""Every payment link sent for a booking (or one folio), newest first,
	with what became of it. An open link also says what its gateway reports
	now (status, expires_at); a gateway that cannot answer leaves them
	empty and never breaks the list. An open link of a bill that is closed
	takes no more money (its page says so): its status is "closed"."""
	if not reservation and not folio:
		frappe.throw(_("Pick a booking or a folio."))
	from kamra.payments import RECORD
	filters = {"folio": folio} if folio else {"reservation": reservation}
	rows = frappe.get_all(RECORD, filters=filters, order_by="creation desc", limit=100, fields=[
		"link_id", "amount", "currency", "url", "state", "creation", "owner", "property",
		"annulled_by", "annulled_at", "late_payment", "sent_at", "folio", "name", "expires_at"])
	from frappe.utils import get_fullname
	from kamra.payments import learn_link
	status_of = _link_status_reader()
	closed = set(frappe.get_all("Folio", filters={
		"name": ("in", list({r.folio for r in rows if r.state == "Open" and r.folio}) or [""]),
		"status": "Closed"}, pluck="name"))
	out = []
	for row in rows:
		live = ({"status": "closed"} if row.folio in closed
		        else status_of(row.property, row.link_id)) if row.state == "Open" else None
		if live and not row.expires_at and live.get("status") in ("pending", "expired"):
			learn_link(row.name, live)  # once: a record with no date reads as open for ever
		out.append({
			"link_id": row.link_id, "amount": flt(row.amount), "currency": row.currency, "url": row.url,
			"state": row.state, "creation": str(row.creation), "owner": get_fullname(row.owner),
			"annulled_by": get_fullname(row.annulled_by) if row.annulled_by else None,
			"annulled_at": str(row.annulled_at) if row.annulled_at else None,
			"late_payment": bool(row.late_payment),
			"sent_at": str(row.sent_at) if row.sent_at else None,
			"status": (live or {}).get("status"), "expires_at": (live or {}).get("expires_at"),
		})
	return out


def _link_status_reader():
	"""(property, link_id) -> {status, expires_at} | None, from the gateway;
	any failure (no gateway, test mode, unreachable) is None."""
	from kamra import localization as loc
	from kamra.payments import _settings

	def read(property: str, link_id: str) -> dict | None:
		try:
			settings = _settings(property)
			if settings.test_mode:
				return None
			return loc.gateway_link_status(loc.pack_for(property), settings, link_id)
		except Exception:
			frappe.clear_last_message()
			return None
	return read


@frappe.whitelist(methods=["POST"])
@require_perm("Folio", "bill")
@retry_lost_race(asks_again=True)
def payment_link_sent(link_id: str) -> dict:
	"""The desk copied a payment link, or opened WhatsApp with it, to send it to
	the guest: the link's time, and the booking's if it waits for that payment,
	count from now (payments.link_sent)."""
	from kamra.payments import RECORD, link_sent
	row = frappe.db.get_value(RECORD, {"link_id": link_id}, ["folio", "property"], as_dict=True)
	if not row:
		frappe.throw(_("No payment link {0}.").format(link_id), frappe.DoesNotExistError)
	assert_property_access(frappe.db.get_value("Folio", row.folio, "property") or row.property)
	link_sent(link_id)
	return {"ok": True}


@frappe.whitelist(methods=["POST"])
@require_perm("Folio", "bill")
@retry_lost_race(asks_again=True)
def annul_payment_link(link_id: str) -> dict:
	"""Annul a payment link the guest has not paid: the gateway stops taking
	money on it and whoever opens it is told it is no longer valid."""
	from kamra.payments import RECORD, annul_link
	row = frappe.db.get_value(RECORD, {"link_id": link_id}, ["folio", "reservation", "property"], as_dict=True)
	if not row:
		frappe.throw(_("No payment link {0}.").format(link_id), frappe.DoesNotExistError)
	assert_property_access(frappe.db.get_value("Folio", row.folio, "property") or row.property)
	link = annul_link(link_id)
	out = {"link": {k: link.get(k) for k in (
		"link_id", "amount", "currency", "state", "annulled_by", "annulled_at", "late_payment")}}
	if row.reservation:
		out["deposit"] = _desk_deposit_state(frappe.get_doc("Reservation", row.reservation))
	return out


@frappe.whitelist()
@require_perm("Housekeeping Task", "do_housekeeping")
def hk_queue(property: str):
	"""The housekeeper's phone view: prioritized task queue + room board.
	Checkout cleans for rooms with an arrival today jump the queue."""
	today = nowdate()
	arriving_rooms = set(frappe.get_all(
		"Reservation",
		filters={"property": property, "status": "Confirmed",
		         "check_in_date": today, "room": ("is", "set")},
		pluck="room",
	))

	tasks = frappe.get_all(
		"Housekeeping Task",
		filters={"property": property,
		         "status": ("in", ["Pending", "In Progress"])},
		fields=["name", "room", "task_type", "priority", "status", "notes",
		        "assigned_to_user", "assignment_status", "due_by", "creation"],
		order_by="creation asc",
	)
	me = frappe.session.user
	now_dt = now_datetime()
	prio_rank = {"Urgent": 0, "High": 1, "Medium": 2, "Low": 3}
	for t in tasks:
		t["arrival_today"] = t.room in arriving_rooms
		t["room_number"] = (t.room or "").split("-")[-1]
		t["mine"] = bool(t.assigned_to_user) and t.assigned_to_user == me
		t["claimable"] = not t.assigned_to_user
		t["overdue"] = bool(t.due_by and get_datetime(t.due_by) < now_dt)
	tasks.sort(key=lambda t: (
		not t["arrival_today"],
		0 if t.task_type == "Checkout Clean" else 1,
		prio_rank.get(t.priority, 9),
		str(t.creation),
	))

	rooms = frappe.get_all(
		"Room",
		filters={"property": property},
		fields=["name", "room_number", "floor", "housekeeping_status",
		        "occupancy_status"],
		order_by="room_number asc",
	)

	# guest context the housekeeper needs on the floor: who's in the room or
	# arriving, whether they're a VIP, their requests and arrival timing
	ctx = {}
	stays = frappe.get_all(
		"Reservation",
		filters={"property": property, "room": ("is", "set"),
		         "status": ("in", ["Confirmed", "Checked In"]),
		         "check_in_date": ("<=", today), "check_out_date": (">=", today)},
		fields=["property", "channel", "room", "guest", "guest_name", "status", "special_requests",
		        "eta", "check_in_date", "check_out_date"],
	) + frappe.get_all(
		"Reservation",
		filters={"property": property, "room": ("is", "set"),
		         "status": "Confirmed", "check_in_date": today},
		fields=["property", "channel", "room", "guest", "guest_name", "status", "special_requests",
		        "eta", "check_in_date", "check_out_date"],
	)
	vips = set(frappe.get_all(
		"Guest", filters={"name": ("in", [s.guest for s in stays if s.guest]), "vip": 1},
		pluck="name")) if stays else set()
	from kamra.channel_manager import printable_requests
	for s in stays:
		c = ctx.setdefault(s.room, {})
		if s.guest in vips:
			c["vip"] = 1
		# what the guest asked for, without Kamra's own lines for the desk
		requests = printable_requests(s)
		if requests:
			c["special_requests"] = requests
		if str(s.check_in_date) == today:
			c["arrival_today"] = 1
			c["eta"] = str(s.eta or "")
			c["arriving_guest"] = s.guest_name
		if str(s.check_out_date) == today:
			c["departure_today"] = 1
		if s.status == "Checked In":
			c["in_house_guest"] = s.guest_name

	for r in rooms:
		r["arrival_today"] = r.name in arriving_rooms
		r.update(ctx.get(r.name, {}))
	# tasks carry the same context so a card can show the VIP star inline
	for t in tasks:
		c = ctx.get(t.room, {})
		t["vip"] = c.get("vip", 0)
		t["special_requests"] = t.get("special_requests") or c.get("special_requests")
		t["eta"] = c.get("eta")

	# completion media (proof-of-clean photos/videos) attached to each task
	task_names = [t.name for t in tasks]
	media = {}
	if task_names:
		for f in frappe.get_all(
			"File",
			filters={"attached_to_doctype": "Housekeeping Task",
			         "attached_to_name": ("in", task_names)},
			fields=["attached_to_name", "file_url"], order_by="creation asc"):
			media.setdefault(f.attached_to_name, []).append(f.file_url)
	for t in tasks:
		t["media"] = media.get(t.name, [])

	return {"date": today, "tasks": tasks, "rooms": rooms}


@frappe.whitelist()
@require_perm("Housekeeping Task", "do_housekeeping")
@retry_lost_race(turn=property_of("Housekeeping Task", "task"))
def hk_update_task(task: str, status: str, expected: str | None = None):
	"""Start or complete a housekeeping task from the phone.

	`expected` is the status the phone last saw - sent by a change queued
	during an outage (#228). If the task moved on meanwhile it is refused,
	never applied over someone else's change.

	An Inspection is completed by passing it: Done on an inspection is taken
	as Verified, which moves the room to Ready (inspection required by the
	turnover profile) or Inspected - never back to plain Clean. Verifying -
	an inspection or anyone's clean - is a supervisor's call, the same rule
	set_housekeeping_status applies to Inspected / Ready."""
	if status not in ("In Progress", "Done", "Verified"):
		frappe.throw(_("Status must be In Progress, Done or Verified."))
	doc = frappe.get_doc("Housekeeping Task", task)
	number = frappe.db.get_value("Room", doc.room, "room_number") or doc.room
	_offline_conflict(f"{_(doc.task_type)} · {_('Room {0}').format(number)}", expected, doc.status, status,
	                  "task status")
	if status == "In Progress" and doc.status in ("Done", "Verified"):
		# closed meanwhile (the room was marked clean by hand): it would be open again with nothing to clean
		frappe.throw(_("Task {0} is already {1}.").format(
			doc.name, _(doc.status, context="task status").lower()))
	if doc.task_type == "Inspection" and status == "Done":
		status = "Verified"
	if status == "Verified" and not _is_room_supervisor():
		frappe.throw(_("Only a housekeeping supervisor can pass an inspection "
		               "or verify a clean."), frappe.PermissionError)
	doc.status = status
	doc.save()
	if status in ("Done", "Verified"):
		from kamra.savings import log_action
		log_action("housekeeping_done", "Housekeeping Task", doc.name,
		           doc.property, minutes_saved=3,
		           rationale=f"{doc.task_type} for {doc.room} closed from mobile",
		           channel="API")
	return {"ok": True, "task": doc.name, "status": doc.status}


@frappe.whitelist(methods=["POST"])
@require_perm("Housekeeping Task", "do_housekeeping")
def hk_upload_media(task: str):
	"""Attach a completion photo/video (proof of clean) to a housekeeping task.

	Uploaded from the housekeeper's phone while the room is being serviced. Stored
	private (whoever reads the task sees it) and attached to the task, so it stays with the record after the task
	closes and drops out of the live queue."""
	if not frappe.db.exists("Housekeeping Task", task):
		frappe.throw(_("Task not found."))
	req = getattr(frappe.local, "request", None)
	files = getattr(req, "files", {}) if req else {}
	if "file" not in files:
		frappe.throw(_("No file uploaded."))
	f = files["file"]
	_check_upload_ext(f.filename, _IMAGE_EXTS | _VIDEO_EXTS)
	content = f.stream.read()
	if len(content) > 25 * 1024 * 1024:
		frappe.throw(_("File is too large - keep photos/videos under 25 MB."))
	# endpoint-gated (Kamra authorizes on the route, not the doctype), so the
	# File is created ignore_permissions and attached to the task.
	saved = frappe.get_doc({
		"doctype": "File",
		"file_name": f.filename,
		"content": content,
		"attached_to_doctype": "Housekeeping Task",
		"attached_to_name": task,
		# a guest's room, sometimes with their things in it: for staff only
		"is_private": 1,
	}).insert(ignore_permissions=True)
	from kamra.savings import log_action
	log_action("hk_media_upload", "Housekeeping Task", task,
	           frappe.db.get_value("Housekeeping Task", task, "property"),
	           rationale=f"Completion media added to {task}", channel="API")
	return {"file_url": saved.file_url, "file_name": saved.file_name}


@frappe.whitelist(methods=["POST"])
@require_perm("Housekeeping Task", "do_housekeeping")
def hk_delete_media(task: str, file_url: str):
	"""Remove a completion photo/video from a housekeeping task."""
	name = frappe.db.get_value("File", {
		"attached_to_doctype": "Housekeeping Task",
		"attached_to_name": task,
		"file_url": file_url,
	})
	if not name:
		frappe.throw(_("That file is not attached to this task."))
	frappe.delete_doc("File", name, ignore_permissions=True)
	return {"ok": True}


@frappe.whitelist()
@require_perm("Housekeeping Task", "do_housekeeping")
def hk_task_media(task: str):
	"""Completion photos/videos attached to one housekeeping task (newest first)."""
	return frappe.get_all(
		"File",
		filters={"attached_to_doctype": "Housekeeping Task",
		         "attached_to_name": task},
		fields=["file_url"], order_by="creation desc", pluck="file_url")


@frappe.whitelist()
@require_perm("Room", "update_rooms")
def hk_room_media(room: str):
	"""Photos/videos from the room's LATEST cleaning only - so the front desk
	sees just the most recent clean, not older cycles. Lets reception confirm a
	room is genuinely guest-ready."""
	tasks = frappe.get_all("Housekeeping Task", filters={"room": room}, pluck="name")
	if not tasks:
		return []
	# the newest attached file marks the most recent cleaning that has media
	latest = frappe.get_all(
		"File",
		filters={"attached_to_doctype": "Housekeeping Task",
		         "attached_to_name": ("in", tasks)},
		fields=["attached_to_name"], order_by="creation desc", limit=1)
	if not latest:
		return []
	return frappe.get_all(
		"File",
		filters={"attached_to_doctype": "Housekeeping Task",
		         "attached_to_name": latest[0].attached_to_name},
		fields=["file_url"], order_by="creation asc", pluck="file_url")


def _hk_staff(property: str) -> list[dict]:
	"""Enabled staff who can work housekeeping tasks at this property: a
	Housekeeping or Housekeeping Supervisor role, and no property
	restriction that leaves this one out."""
	holders = set(frappe.get_all(
		"Has Role",
		filters={"role": ("in", ["Housekeeping", "Housekeeping Supervisor"]),
		         "parenttype": "User",
		         "parent": ("not in", ["Administrator", "Guest"])},
		pluck="parent"))
	if not holders:
		return []
	restricted: dict[str, set] = {}
	for p in frappe.get_all("User Permission",
	                        filters={"user": ("in", list(holders)), "allow": "Property"},
	                        fields=["user", "for_value"]):
		restricted.setdefault(p.user, set()).add(p.for_value)
	users = frappe.get_all(
		"User", filters={"name": ("in", list(holders)), "enabled": 1},
		fields=["name", "full_name"], order_by="full_name asc")
	return [{"user": u.name, "full_name": u.full_name or u.name}
	        for u in users
	        if u.name not in restricted or property in restricted[u.name]]


@frappe.whitelist()
@require_perm("Housekeeping Task", "supervise")
def hk_staff(property: str):
	"""Who a supervisor can hand a housekeeping task to at this property."""
	from kamra.crs import assert_property_access
	assert_property_access(property)
	return _hk_staff(property)


@frappe.whitelist(methods=["POST"])
@require_perm("Housekeeping Task", "do_housekeeping")
@retry_lost_race(turn=property_of("Housekeeping Task", "task"))
def hk_assign_task(task: str, user: str):
	"""A supervisor hands a task to a specific housekeeper (awaits accept).
	Attendants take work from the pool with hk_claim_task; handing a task to
	someone else is the supervisor's (or desk's) call, and only to a
	housekeeper who can work this property."""
	if not _is_room_supervisor():
		frappe.throw(_("Only a housekeeping supervisor can assign tasks."),
		             frappe.PermissionError)
	doc = frappe.get_doc("Housekeeping Task", task)
	if doc.status not in ("Pending", "In Progress"):
		frappe.throw(_("Task {0} is already {1}.").format(
			doc.name, _(doc.status, context="task status").lower()))
	if user not in {s["user"] for s in _hk_staff(doc.property)}:
		frappe.throw(_("{0} is not housekeeping staff at this property.").format(user))
	doc.assigned_to_user = user
	doc.assignment_status = "Assigned"
	doc.save()
	from kamra.savings import log_action
	log_action("hk_assign", "Housekeeping Task", doc.name, doc.property,
	           rationale=f"{doc.task_type} {doc.room} → {user}")
	return {"ok": True, "assignment_status": "Assigned", "assigned_to_user": user}


@frappe.whitelist(methods=["POST"])
@require_perm("Housekeeping Task", "do_housekeeping")
@retry_lost_race(turn=property_of("Housekeeping Task", "task"))
def hk_claim_task(task: str):
	"""A housekeeper takes an unassigned task from the pool for themselves."""
	doc = frappe.get_doc("Housekeeping Task", task)
	if doc.assigned_to_user and doc.assigned_to_user != frappe.session.user:
		frappe.throw(_("Already taken by {0}.").format(doc.assigned_to_user))
	doc.assigned_to_user = frappe.session.user
	doc.assignment_status = "Accepted"
	doc.save()
	return {"ok": True, "assignment_status": "Accepted"}


@frappe.whitelist(methods=["POST"])
@require_perm("Housekeeping Task", "do_housekeeping")
@retry_lost_race(turn=property_of("Housekeeping Task", "task"))
def hk_accept_task(task: str):
	"""The assigned housekeeper accepts the task handed to them."""
	doc = frappe.get_doc("Housekeeping Task", task)
	doc.assignment_status = "Accepted"
	if not doc.assigned_to_user:
		doc.assigned_to_user = frappe.session.user
	doc.save()
	return {"ok": True, "assignment_status": "Accepted"}


@frappe.whitelist(methods=["POST"])
@require_perm("Housekeeping Task", "do_housekeeping")
@retry_lost_race(turn=property_of("Housekeeping Task", "task"))
def hk_reject_task(task: str, reason: str = ""):
	"""Decline a task - it drops back into the pool for someone else,
	keeping the reason on record."""
	doc = frappe.get_doc("Housekeeping Task", task)
	who = doc.assigned_to_user or frappe.session.user
	doc.assigned_to_user = None
	doc.assignment_status = "Unassigned"
	doc.reject_reason = f"{who}: {reason}" if reason else who
	doc.save()
	from kamra.savings import log_action
	log_action("hk_reject", "Housekeeping Task", doc.name, doc.property,
	           rationale=f"{who} declined {doc.task_type} {doc.room}: {reason}")
	return {"ok": True, "assignment_status": "Unassigned"}


@frappe.whitelist(methods=["POST"])
@require_perm("Room", "update_rooms")
@retry_lost_race(turn=asked_property)
def hk_log_item(property: str, item_description: str, condition: str = "Found",
                room: str | None = None):
	"""A floor housekeeper logs a lost/found/missing/damaged item from the
	phone. Lands in the Lost & Found register for the desk to reconcile."""
	doc = frappe.get_doc({
		"doctype": "Lost And Found Item",
		"property": property,
		"item_description": item_description,
		"condition": condition,
		"found_in_room": room or None,
		"found_on": nowdate(),
		"found_by": frappe.session.user,
		"status": "In Storage",
	}).insert()
	from kamra.savings import log_action
	log_action("lost_found_logged", "Lost And Found Item", doc.name, property,
	           rationale=f"{condition}: {item_description}"
	                     + (f" in {room}" if room else ""))
	return {"ok": True, "name": doc.name}


@frappe.whitelist(methods=["POST"])
@require_perm("Folio", "bill")
@retry_lost_race(turn=property_of("Room", "room"))
def hk_post_consumable(room: str, charge_type: str, description: str,
                       amount: float):
	"""Post what was found in the room - minibar consumption or laundry - onto
	the in-house guest's folio, from the housekeeping phone app. Scoped to those
	two types. It is a charge to the guest: whoever may bill them posts it (the
	front desk, an admin), not an account that only cleans."""
	if charge_type not in ("Minibar", "Laundry"):
		frappe.throw(_("Housekeeping can only post Minibar or Laundry."))
	if float(amount) <= 0:
		frappe.throw(_("Amount must be positive."))
	res = frappe.db.get_value(
		"Reservation",
		{"room": room, "status": "Checked In"},
		["name", "property"], as_dict=True)
	if not res:
		frappe.throw(_("No checked-in guest in that room to bill."))
	from kamra.pos import assert_room_charges_allowed
	assert_room_charges_allowed(res.name)
	# post through the governed agent user (same pattern as public bookings):
	# the caller is authorized above and scoped to two charge types, and
	# GST is still resolved server-side. Attribution is stamped below.
	# laundry is a taxable service at the country pack's services rate (the
	# same rate a Laundry Order bills at); minibar resolves to the F&B rate
	# inside post_stay_charge
	gst_rate = 0
	if charge_type == "Laundry":
		from kamra.localization import pack_for, services_tax_rate
		gst_rate = services_tax_rate(pack_for(res.property), res.property)
	with act_as(AGENT_EMAIL):
		out = post_stay_charge(res.name, charge_type, description, float(amount),
		                       gst_rate=gst_rate)
	from kamra.savings import log_action
	from kamra.localization import money_text
	log_action("hk_charge", "Folio", out.get("folio"), res.property,
	           rationale=f"{charge_type} {money_text(res.property, amount)} "
	                     f"to {room} ({description})")
	return {"ok": True, "folio": out.get("folio"), "balance": out.get("balance")}


@frappe.whitelist()
@require_perm("Service Ticket", "handle_requests")
def create_ticket(property: str, subject: str, category: str,
                  priority: str = "Medium", room: str | None = None,
                  reservation: str | None = None, guest: str | None = None,
                  description: str | None = None, source: str = "Manual",
                  rooms: list | str | None = None):
	"""Create a guest-request ticket. This is also the agent tool for
	'guest wants towels / AC is broken' - PRD FR-42.

	rooms: more rooms with the same problem (a floor's Wi-Fi, say). Each
	room gets its own ticket, all linked to the first one."""
	if isinstance(rooms, str):
		rooms = (frappe.parse_json(rooms) if rooms.strip().startswith("[")
		         else [r.strip() for r in rooms.split(",")])
	listed = list(dict.fromkeys(r for r in [room, *(rooms or [])] if r)) or [None]
	created = []
	for each in listed:
		created.append(frappe.get_doc({
			"doctype": "Service Ticket",
			"property": property,
			"subject": subject,
			"category": category,
			"priority": priority,
			"room": each,
			"linked_to": created[0].name if created else None,
			"reservation": reservation or None,
			"guest": guest or None,
			"description": description,
			"source": source,
		}).insert())
	doc = created[0]
	if source in ("AI Agent", "WhatsApp", "Voice", "QR"):
		from kamra.savings import log_action
		log_action("create_ticket", "Service Ticket", doc.name, property,
		           minutes_saved=4,
		           rationale=f"Captured request without staff: {subject}",
		           agent_name="Concierge",
		           # the ticket source names who raised it; the log channel
		           # names how it reached Kamra (an AI agent is API)
		           channel=({"AI Agent": agent_channel() or "API", "QR": "API"}
		                    .get(source, source)))
	out = {"ticket": doc.name, "due_by": str(doc.due_by)}
	if len(created) > 1:
		out["tickets"] = [d.name for d in created]
	return out


@frappe.whitelist()
@require_perm("Service Ticket", "handle_requests")
def tickets_list(property: str, show_closed: int = 0):
	filters = {"property": property}
	if not int(show_closed):
		filters["status"] = ("in", ["Open", "In Progress"])
	rows = frappe.get_all(
		"Service Ticket",
		filters=filters,
		fields=["name", "subject", "category", "priority", "status", "source",
		        "room", "guest_name", "due_by", "resolved_on", "breached",
		        "assigned_to_user", "creation"],
		order_by="creation desc",
		limit=200,
	)
	now = str(frappe.utils.now_datetime())
	for r in rows:
		r["overdue"] = bool(
			r.status in ("Open", "In Progress")
			and r.due_by and str(r.due_by) < now
		)
	return rows


@frappe.whitelist()
@require_perm("Service Ticket", "handle_requests")
def advance_ticket(ticket: str, status: str, resolution_note: str | None = None):
	allowed = {"In Progress", "Resolved", "Closed", "Cancelled"}
	if status not in allowed:
		frappe.throw(_("Status must be one of {0}").format(sorted(allowed)))
	doc = frappe.get_doc("Service Ticket", ticket)
	doc.status = status
	if resolution_note:
		doc.resolution_note = resolution_note
	doc.save()
	return {"ticket": doc.name, "status": doc.status,
	        "breached": bool(doc.breached)}


@frappe.whitelist()
@require_perm("Folio", "view_folio")
def get_folio(reservation: str):
	"""Folio for a reservation - opens one if the guest is checked in."""
	name = frappe.db.get_value(
		"Folio", {"reservation": reservation, "folio_type": "Guest"}
	)
	if not name:
		res = frappe.get_doc("Reservation", reservation)
		if res.status not in ("Checked In", "Checked Out"):
			return None
		from kamra.folio import open_folio
		name = open_folio(res)
	folio = frappe.get_doc("Folio", name)
	return folio.as_dict()


@frappe.whitelist(methods=["POST"])
@require_perm("Folio", "bill")
@retry_lost_race(turn=stay_property)
def open_booking_folio(reservation: str) -> str:
	"""Open the folio of a confirmed booking before its check-in, so an extra can be
	charged and paid ahead; the one it has, if it has one. What the booking costs
	stays the same. Not with an advance on no folio (`advance_paid`): with one open,
	what is paid is read from it, and that money would stop counting. Returns the
	folio. Not an agent tool."""
	from kamra.crs import assert_property_access
	res = frappe.get_doc("Reservation", reservation, for_update=True)
	assert_property_access(res.property)
	return _open_before_check_in(res)


def _open_before_check_in(res) -> str:
	"""open_booking_folio, for who has already checked who asks and holds the booking."""
	from kamra.folio import _guest_folio_of, open_folio
	from kamra.localization import money_text
	if res.status != "Confirmed":
		frappe.throw(_("Before check-in, a folio is opened only on a confirmed booking."))
	if existing := _guest_folio_of(res.name):
		return existing
	if flt(res.advance_paid) > 0:
		frappe.throw(_("This booking has an advance of {0} that is on no folio. With the folio open that advance would "
		               "stop counting, so it is not opened before check-in.").format(
			money_text(res.property, flt(res.advance_paid))))
	name = open_folio(res)
	from kamra.savings import log_action
	log_action("open_folio", "Folio", name, res.property, rationale=f"Folio opened before check-in on {res.name}")
	return name


@frappe.whitelist()
@require_perm("Folio", "bill")
@retry_lost_race(turn=folio_property)
def add_folio_charge(folio: str, charge_type: str, description: str,
                     amount: float, gst_rate: float = 0,
                     posting_date: str | None = None, is_alcohol: int = 0,
                     reservation: str | None = None, idempotency_key: str | None = None):
	"""Put one charge on a bill, typed by the desk. Pass idempotency_key (one per charge): a retry with the same key
	returns the folio without charging again."""
	_refuse_opening_balance(charge_type)
	_refuse_discount_charge(charge_type)
	key = (idempotency_key or "").strip() or None
	if landed := _charged_with_key(key, parent=folio):
		return {**frappe.get_doc("Folio", landed).as_dict(), "idempotent_replay": 1}
	# check what the caller sent, before the hotel's own rules pick a rate
	_check_charge_amount_and_tax(
		frappe.db.get_value("Folio", folio, "property"), amount, gst_rate)
	return _post_folio_charge(folio, charge_type, description, amount,
	                          gst_rate, posting_date, is_alcohol, reservation, idempotency_key=key)


def _charged_with_key(key: str | None, **where) -> str | None:
	"""The folio a charge with this idempotency key already stands on: of that folio (parent), or of that stay
	(reservation: its group's bill may be another room's). A voided one does not stand. The caller holds the property
	(retry_lost_race's turn), so a double submit sees the first."""
	if not key:
		return None
	rows = frappe.get_all("Folio Charge", filters={"idempotency_key": key, "parenttype": "Folio", **where},
	                      fields=["name", "parent"])
	return next((r.parent for r in rows if not frappe.db.exists("Folio Charge", {"reversal_of": r.name})), None)


def _refuse_discount_charge(charge_type: str):
	"""A charge posted by hand is a positive amount, so one typed as
	"Discount" put the discount on top of what the guest owes. (Kamra's own
	voucher line is a minus line, written without these endpoints.)"""
	if charge_type == "Discount":
		frappe.throw(_("A discount can't be posted as a charge: it would add to "
		               "the bill. Use Give a discount, or pass an allowance."))


def _refuse_opening_balance(charge_type: str):
	"""An opening balance is carried over by the go-live import only - a
	hand-posted one would look like an old-system balance to the audit."""
	if charge_type == "Opening Balance":
		frappe.throw(_("Opening balances are posted by the go-live import "
		             "only (Go-live import screen)."))
	if charge_type == "Rate Adjustment":
		frappe.throw(_("Rate adjustments are posted by Kamra when a stay's rate "
		             "changes. Post an allowance to give money back."))


def _post_folio_charge(folio: str, charge_type: str, description: str,
                       amount: float, gst_rate: float = 0,
                       posting_date: str | None = None, is_alcohol: int = 0,
                       reservation: str | None = None, stay_date: str | None = None,
                       idempotency_key: str | None = None):
	"""Put one charge on a bill. Not whitelisted and does no amount or rate
	check: a caller that takes an amount or rate from outside calls
	_check_charge_amount_and_tax on it first. Code that posts rates the
	hotel itself decided (the agent's post_stay_charge, banquet billing)
	calls this directly. `stay_date`: the night it is taxed as, when it is not
	the day it is posted (folio.party_difference)."""
	_refuse_opening_balance(charge_type)
	doc = frappe.get_doc("Folio", folio)
	if doc.status == "Closed":
		frappe.throw(_("Folio is closed."))
	if int(is_alcohol or 0) and doc.folio_type in ("Company", "Group"):
		frappe.throw(_("Alcohol cannot be billed to a company folio - "
		             "post it to the guest folio."))
	# tax is the hotel's rule, not the caller's guess - without this an
	# F&B/minibar charge posted without a rate lands on the bill untaxed
	from kamra.business_date import assert_transaction_date
	from kamra.ledger import code_for_charge_type, record_charge_ledger
	bd = assert_transaction_date(doc.property, posting_date, label="Posting date")
	gst_rate = _resolve_charge_gst(doc.property, charge_type, description,
	                               int(is_alcohol or 0), float(gst_rate or 0),
	                               folio=doc.name,
	                               reservation=reservation or doc.reservation,
	                               posting_date=stay_date or bd)
	code = code_for_charge_type(charge_type)
	doc.append("charges", {
		"posting_date": bd,
		"stay_date": stay_date,
		"idempotency_key": idempotency_key,
		"charge_type": charge_type,
		"transaction_code": code,
		"reservation": reservation or doc.reservation,
		"description": description,
		"qty": 1,
		"rate": float(amount),
		"amount": float(amount),
		"gst_rate": float(gst_rate),
		"is_alcohol": 1 if int(is_alcohol or 0) else 0,
	})
	from kamra.folio import _recalculate
	_recalculate(doc)
	doc.save(ignore_permissions=True)
	charge = doc.charges[-1]
	try:
		record_charge_ledger(doc, charge.as_dict())
	except LOST:
		raise  # the whole transaction is gone, the folio line included
	except Exception:
		from kamra.privacy import guest_traceback
		frappe.log_error(title="ledger charge write failed", message=guest_traceback(doc))
	from kamra.localization import money_text
	from kamra.savings import log_action
	log_action("post_charge", "Folio", doc.name, doc.property,
	           rationale=f"{charge_type}: {description} "
	                     f"{money_text(doc.property, amount)}")
	from kamra.webhooks import emit_folio_posted
	emit_folio_posted(doc, charge)
	from kamra.whatsapp import queue_room_charge_alert
	queue_room_charge_alert(doc, charge)
	return doc.as_dict()




# foreign money arrives as notes or a wire; a card terminal charges home currency
FX_PAYMENT_MODES = ("Cash", "Bank Transfer")


def _pin_guard(folio: str, pin=None):
	from kamra.authz import require_cashier_pin
	require_cashier_pin(frappe.db.get_value("Folio", folio, "property"), pin)

@frappe.whitelist()
@require_perm("Folio", "bill")
@retry_lost_race(turn=folio_property)
def add_folio_payment(folio: str, mode: str, amount: float,
                      reference: str | None = None, pin: str | None = None,
                      kind: str = "Payment", currency: str | None = None,
                      idempotency_key: str | None = None,
                      card_network: str | None = None,
                      card_last4: str | None = None,
                      guest_card: int | str | None = None):
	"""Record money received on the stay ledger. kind labels WHY it came
	in - Payment (against the bill), Advance (collected before/at
	check-in) or Security Deposit (held, refundable). Refunds go through
	refund_folio_payment so they can never be entered by accident.

	On a booking still waiting for its payment, a Payment or an Advance is
	the booking's own: it is kept as an Advance, adds to advance_paid and
	confirms the booking once it covers what was asked (_pay_held_booking).
	On a group's bill it is every room's, never the main room's own: the rooms
	that wait are confirmed together once it covers them (kamra.group_deposit).

	currency: leave out (or pass the home currency) for a normal payment.
	A foreign code means `amount` is the foreign money received (cash or a
	bank transfer); the server converts it at today's buy rate, posts the
	home amount and keeps the foreign amount and rate on the row.
	A retry with the same idempotency_key returns the folio without
	posting again.

	card_network / card_last4: for a Card payment, the network from the card
	machine slip (Visa, RuPay, ...) and optionally the last 4 digits. Kept on
	the payment and the till entry so collections can be split by network."""
	if kind not in ("Payment", "Advance", "Security Deposit"):
		frappe.throw(_("kind must be Payment, Advance or Security Deposit."))
	if float(amount) <= 0:
		frappe.throw(_("Amount must be positive."))
	from kamra.group_money import bill_to_pay
	folio = bill_to_pay(folio)  # the group's, not open yet, that the check-out sheet asks for
	_pin_guard(folio, pin)
	held = _booking_waiting_for_payment(folio)
	group = None if kind == "Security Deposit" else frappe.db.get_value(
		"Folio", {"name": folio, "folio_type": "Group"}, "group_booking")
	if group:
		from kamra.group_deposit import lock_waiting
		lock_waiting(group)
	if held and kind == "Payment":
		kind = "Advance"
	key = (idempotency_key or "").strip() or None
	if key:
		# serialize posts on this folio so a double submit sees the first
		frappe.db.get_value("Folio", folio, "name", for_update=True)
		if _already_paid(key, amount, mode, currency, folio=folio):
			out = frappe.get_doc("Folio", folio).as_dict()
			out["idempotent_replay"] = 1
			return out
	doc = frappe.get_doc("Folio", folio)
	if kind == "Advance" and doc.reservation and (doc.folio_type or "Guest") == "Guest":
		from kamra.channel_payments import refuse_platform_money
		refuse_platform_money(doc.reservation, amount, currency)
	from kamra.localization import assert_payment_mode
	assert_payment_mode(doc.property, mode)
	from kamra.card_network import clean as clean_card
	card_network, card_last4 = clean_card(mode, card_network, card_last4)
	from kamra.business_date import get_business_date
	from kamra.cashier import record_cashier_txn, require_open_session
	from kamra.ledger import fx_to_home, home_currency, payment_rate, round_cents
	bd = get_business_date(doc.property)
	# Property currency — never leave Folio Payment on the INR schema default (#341)
	currency_home = home_currency(doc.property)
	fx = None
	foreign = bool(currency and currency.strip().upper() != currency_home)
	if mode == "Foreign Cash":
		if not foreign:
			frappe.throw(_("Foreign Cash needs the currency of the notes received."))
		mode = "Cash"
	if foreign:
		if mode not in FX_PAYMENT_MODES:
			frappe.throw(_("Foreign currency is taken as Cash or Bank Transfer "
			             "only. A card is charged in the hotel's currency."))
		if kind == "Security Deposit":
			frappe.throw(_("Take a security deposit in the hotel's currency: "
			             "it is refunded in that currency."))
		r = payment_rate(doc.property, currency)
		fx = {"currency": r["currency"], "fx_amount": round_cents(amount),
		      "exchange_rate": r["rate"]}
		amount = fx_to_home(fx["fx_amount"], r["rate"])
		if amount <= 0:
			frappe.throw(_("Amount must be positive."))
	if doc.reservation and (doc.folio_type or "Guest") == "Guest":
		from kamra.channel_payments import is_virtual_card_payment, refuse_over_the_card
		if is_virtual_card_payment({"idempotency_key": key}):
			refuse_over_the_card(doc.reservation, amount, flt(doc.balance))
	currency = currency_home
	if fx and mode == "Cash":
		# foreign notes are not home cash: their own mode on the folio and
		# the till, so reports agree and the drawer count stays home cash
		mode = "Foreign Cash"
	sess = None
	try:
		sess = require_open_session(doc.property)
	except Exception:
		if "Kamra Agent" not in frappe.get_roles() and \
		   frappe.session.user != "Administrator":
			raise
	from kamra.channel_payments import is_virtual_card_payment
	doc.append("payments", {
		"posting_date": bd,
		"payment_kind": kind,
		"mode": mode,
		"amount": float(amount),
		"reference": reference,
		"card_network": card_network,
		"card_last4": card_last4,
		"currency": currency,
		**(fx or {}),  # an FX row keeps the foreign currency, amount and rate
		"idempotency_key": key,
		# the desk said it was the guest's own card, not the platform's virtual card (channel_payments.card_asks)
		"guest_card": 1 if cint(guest_card) and not is_virtual_card_payment({"idempotency_key": key}) else 0,
	})
	from kamra.folio import _recalculate
	_recalculate(doc)
	doc.save(ignore_permissions=True)
	pay = doc.payments[-1]
	from kamra.cashier import fx_note as note_of
	fx_note = note_of(fx["currency"], fx["fx_amount"], fx["exchange_rate"]) if fx else None
	record_cashier_txn(
		doc.property, "Payment", mode, float(amount),
		folio=doc.name, reference=reference, notes=fx_note, session=sess,
		card_network=card_network, card_last4=card_last4)
	try:
		from kamra.ledger import record_payment_ledger
		record_payment_ledger(doc, pay.as_dict(), session=sess)
	except LOST:
		raise  # the whole transaction is gone, this payment included
	except Exception:
		from kamra.privacy import guest_traceback
		frappe.log_error(title="ledger payment write failed", message=guest_traceback(doc))
	if kind in ("Advance", "Security Deposit"):
		from kamra.webhooks import emit_payment
		emit_payment("deposit.received", doc, pay)
	if kind == "Advance" and doc.reservation and frappe.db.get_value(
			"Reservation", doc.reservation, "status") == "Checked In":
		# an advance taken from a guest already in house pays the stay
		from kamra.ledger import transfer_advances_to_guest
		transfer_advances_to_guest(doc.reservation)
	if kind == "Security Deposit" and doc.reservation and \
	   (doc.folio_type or "Guest") == "Guest":
		# keep the stay's Security Deposit record in step, whichever screen
		# took the money (the deposit panel or the folio's own payment form)
		from kamra.deposit import record_collected
		record_collected(doc.reservation, float(amount), mode)
	elif kind != "Security Deposit":
		# who took which money, for the activity log (a deposit logs its own)
		from kamra.localization import money_text
		from kamra.savings import log_action
		log_action("folio_payment", "Folio", doc.name, doc.property,
		           rationale=f"{kind} {money_text(doc.property, amount)} by {mode}"
		                     + (f" ({fx_note})" if fx_note else "")
		                     + (f" ({reference})" if reference else ""))
	if held and kind == "Advance":
		_pay_held_booking(held, float(amount), fx)
	if kind != "Security Deposit":
		from kamra.group_deposit import money_came_in
		if money_came_in(doc.name):
			doc.reload()
		from kamra.channel_payments import follow_card, pays_by_the_card
		if doc.reservation and pays_by_the_card(doc.reservation, pay) and follow_card(doc.reservation):
			doc.reload()  # the commission the platform kept, on the bill
	return {**doc.as_dict(), "received": float(amount)}


def _booking_waiting_for_payment(folio: str) -> str | None:
	"""The Held / Pending Payment booking this folio belongs to, locked (the
	booking before its folio, as record_advance does), or None. A group's bill
	hangs from its main room but is every room's: None."""
	waiting = ("Held", "Pending Payment")
	name, kind = frappe.db.get_value("Folio", folio, ["reservation", "folio_type"]) or (None, None)
	if not name or kind == "Group" or frappe.db.get_value("Reservation", name, "status") not in waiting:
		return None
	status = frappe.db.get_value("Reservation", name, "status", for_update=True)
	return name if status in waiting else None


def _pay_held_booking(reservation: str, amount: float, fx: dict | None = None) -> None:
	"""Count money just posted on the bill of a booking that waits for its
	payment as that payment, and confirm the booking once nothing of what was
	asked is left. A part of it keeps it waiting (expire_holds never releases
	a booking with money on its bill)."""
	paid = float(frappe.db.get_value("Reservation", reservation, "advance_paid") or 0)
	frappe.db.set_value("Reservation", reservation, "advance_paid", round(paid + amount, 2))
	res = frappe.get_doc("Reservation", reservation)
	# notes have no cents: paid in another currency, it may land some cents short
	short = min(float(fx["exchange_rate"]), 0.05) if fx else 0.0
	if _deposit_state(res)["due"] <= short:
		_confirm_status(res)


MAX_SPLIT_LINES = 20


def _first_folio_property(payments=None, *args, **kwargs) -> str | None:
	"""Whose turn a payment split in parts waits for: its parts are of one guest, so of one hotel."""
	try:
		return folio_property((json.loads(payments) if isinstance(payments, str) else payments)[0]["folio"])
	except (ValueError, TypeError, LookupError):
		return None  # not a list of payments: add_folio_payments says so


@frappe.whitelist(methods=["POST"])
@require_perm("Folio", "bill")
@retry_lost_race(turn=_first_folio_property)
def add_folio_payments(payments, pin: str | None = None):
	"""Record several payments in one request: one guest settling a bill
	part by cash, part by card, part by UPI.

	`payments` is a list of {folio, mode, amount, reference?, kind?,
	idempotency_key?, card_network?, card_last4?}. Each row is posted exactly as add_folio_payment
	posts it (till, ledger, activity log), and all rows share one
	transaction, so if any row is refused none is kept and the folio is
	never left half-paid. Returns the folios touched and how many rows
	were posted (idempotent_replay: some were there already, by their key)."""
	if isinstance(payments, str):
		payments = json.loads(payments)
	if not isinstance(payments, list) or not payments:
		frappe.throw(_("Give at least one payment."))
	if len(payments) > MAX_SPLIT_LINES:
		frappe.throw(_("At most {0} payments at a time.").format(MAX_SPLIT_LINES))
	for i, row in enumerate(payments, 1):
		if not isinstance(row, dict) or not row.get("folio") or not row.get("mode"):
			frappe.throw(_("Payment {0}: a folio and a mode are needed.").format(i))
		if float(row.get("amount") or 0) <= 0:
			frappe.throw(_("Payment {0}: the amount must be positive.").format(i))
	folios: list[str] = []
	replay = False
	# a savepoint, so a refused row undoes the rows before it even when the
	# caller keeps the transaction open (a request would roll back anyway)
	frappe.db.savepoint("split_payment")
	try:
		for row in payments:
			out = add_folio_payment(
				row["folio"], row["mode"], float(row["amount"]),
				reference=(row.get("reference") or "").strip() or None,
				pin=pin, kind=row.get("kind") or "Payment",
				currency=row.get("currency"),
				idempotency_key=row.get("idempotency_key"),
				card_network=row.get("card_network"),
				card_last4=row.get("card_last4"),
			)
			replay = replay or bool(out.get("idempotent_replay"))
			if row["folio"] not in folios:
				folios.append(row["folio"])
	except frappe.QueryDeadlockError:
		raise  # the whole transaction is gone, the rows before this one included
	except Exception:
		frappe.db.rollback(save_point="split_payment")
		raise
	return {"posted": len(payments), "folios": folios, **({"idempotent_replay": 1} if replay else {})}


@frappe.whitelist(methods=["POST"])
@require_perm("Folio", "bill")
@retry_lost_race(turn=folio_property)
def refund_folio_payment(folio: str, amount: float | None = None,
                         mode: str | None = None, reason: str = "",
                         pin: str | None = None,
                         reason_code: str | None = None,
                         supervisor_pin: str | None = None,
                         payment_row: str | None = None,
                         idempotency_key: str | None = None,
                         supervisor: str | None = None,
                         currency: str | None = None):
	"""Give money back on an open folio - a held security deposit at
	checkout, or an over-collected advance. Stored as a negative ledger
	row so every balance still sums exactly; a reason is mandatory.

	payment_row refunds against one payment line: mode defaults to that
	payment's mode (pass Cash to give cash back instead) and amount to what
	is left of it. Without it the refund is set against the payments it gives
	back, one line each (_payments_given_back). A retry with the same idempotency_key returns the first
	refund instead of paying out twice. A Cash refund above the cashier's
	limit (Cashier.max_cash_refund) needs a supervisor: one signed in, or one
	who approves on the spot (supervisor + supervisor_pin).

	currency: the foreign money handed back, as cash or a transfer; `amount` is
	its value in the hotel's currency. A payment made in that currency goes back
	at the rate it came in at, any other at today's (_refund_fx)."""
	key = (idempotency_key or "").strip() or None
	if key:
		# serialize refunds on this folio so a double submit sees the first
		frappe.db.get_value("Folio", folio, "name", for_update=True)
		if _paid_with_key(key, folio=folio):
			return {"ok": True, "idempotent_replay": 1,
			        "balance": frappe.db.get_value("Folio", folio, "balance")}
	if payment_row:
		doc = frappe.get_doc("Folio", folio)
		pay = next((p for p in doc.payments if p.name == payment_row), None)
		if not pay or float(pay.amount or 0) <= 0:
			frappe.throw(_("That payment is not on this folio."))
		if pay.payment_kind == "Security Deposit":
			frappe.throw(_("A security deposit is refunded from the stay's "
			               "deposit (refund_deposit), not from the bill."))
		left = _left_of_payment(doc, pay)
		if left <= 0:
			frappe.throw(_("This payment is already refunded in full."))
		if amount in (None, ""):
			amount = left
		if float(amount) > left + 0.005:
			from kamra.localization import money_text
			frappe.throw(_("Only {0} of this payment is left to refund.").format(
				money_text(doc.property, left)))
		mode = mode or ("Cash" if pay.mode == "Foreign Cash" else pay.mode)
	if amount in (None, "") or not mode:
		frappe.throw(_("Give the amount and the mode to refund."))
	_refuse_over_the_group(frappe.get_doc("Folio", folio), amount)
	return _refund_folio_payment(folio, amount, mode, reason, pin=pin,
	                             reason_code=reason_code,
	                             supervisor_pin=supervisor_pin,
	                             refund_of=payment_row, idempotency_key=key,
	                             supervisor=supervisor, currency=currency)


def _check_cash_refund_limit(property: str, amount: float,
                             supervisor: str | None, supervisor_pin) -> None:
	"""A Cash refund above the caller's limit (their Cashier record, else the
	property's max_cash_refund setting) needs a supervisor: the caller, or
	one who approves on the spot with their own PIN."""
	from kamra.authz import is_supervisor, verify_supervisor
	from kamra.cashier import _cashier_for_user
	from kamra.settings import get_setting
	cashier = _cashier_for_user(property)
	limit = flt(frappe.db.get_value("Cashier", cashier, "max_cash_refund")
	            if cashier else get_setting(property, "max_cash_refund"))
	# ponytail: 0 means no limit, like the other money limits in Settings
	if not limit or float(amount) <= limit + 0.005 or is_supervisor():
		return
	if not supervisor:
		from kamra.localization import money_text
		frappe.throw(_("SUPERVISOR_REQUIRED: a cash refund above {0} needs a "
		               "supervisor's approval.").format(money_text(property, limit)),
		             frappe.PermissionError)
	verify_supervisor(property, supervisor, supervisor_pin)


def _left_of_payment(doc, pay) -> float:
	"""What is left of one payment once its refunds, the desk's and the
	gateway's, are counted."""
	from kamra.payments import refunded_for_payment
	back = -sum(float(p.amount or 0) for p in doc.payments if p.get("refund_of") == pay.name)
	if pay.reference:
		back += refunded_for_payment(doc, pay.reference)
	return round(float(pay.amount or 0) - back, 2)


def _due_back(doc, amount: float, mode: str, refund_of: str | None) -> float:
	"""What a refund of `amount` may give back from this bill: what it has in the guest's
	favour (-balance), or what its card was charged over when the refund goes back to
	that card (_over_on_its_card), whichever is more; or, its card not gone through, what goes
	back before it (channel_payments.back_now). The desk and the gateway alike."""
	from kamra.channel_payments import back_now, is_virtual_card_payment
	now = 0.0
	if doc.folio_type == "Guest" and doc.reservation and not any(
			p.name == refund_of and is_virtual_card_payment(p) for p in doc.payments):
		now = back_now(doc.reservation)
	return max(-float(doc.balance or 0), _over_on_its_card(doc, amount, mode, refund_of), now)


def _refuse_more_than_due(doc, amount: float, mode: str, refund_of: str | None) -> None:
	"""Money goes back only when the guest is in credit; a guest who still owes settles
	first (_due_back). A security deposit release has its own check (kamra.deposit)."""
	if float(amount) <= -float(doc.balance or 0) + 0.005:
		return
	back = _due_back(doc, amount, mode, refund_of)
	if float(amount) <= back + 0.005:
		return
	from kamra.localization import money_text
	if back <= 0:
		frappe.throw(_("The guest owes {0} - nothing is due back to refund.").format(
			money_text(doc.property, doc.balance)))
	frappe.throw(_("Only {0} is due back to the guest - can't refund more than that.").format(
		money_text(doc.property, back)))


def _payments_given_back(doc, amount: float, mode: str) -> list[tuple[str | None, float]]:
	"""[(payment line, part)] a refund nobody set against a payment gives back:
	the ones paid by the same means first, then the newest. A security deposit and
	what a platform collected are never it, nor a line that only brought money back
	from another folio. What no payment explains stays on its own (None)."""
	from kamra.folio import ADVANCE_TO
	rows = [p for p in doc.payments if float(p.amount or 0) > 0 and p.payment_kind in (
		"Payment", "Advance", None, "") and p.mode not in ("OTA Prepaid", "Company Credit")
		and not (p.reference or "").startswith(ADVANCE_TO)]
	cards = _cards_own(doc, rows)
	rows.sort(key=lambda p: (p.name not in cards, p.mode == mode, p.idx or 0), reverse=True)
	left, out = round(float(amount), 2), []
	whole = next((p for p in rows if p.mode == mode and p.name not in cards and _left_of_payment(doc, p) >= left - 0.005), None)
	for p in [whole] if whole else rows:
		part = round(min(left, _left_of_payment(doc, p)), 2)
		if part > 0:
			out.append((p.name, part))
			left = round(left - part, 2)
		if left <= 0:
			break
	if left > 0:
		out.append((None, left))
	return out


def _cards_own(doc, rows: list) -> set:
	"""Of these payments, the platform's virtual card's while it was not charged more than it pays for: a refund is the
	guest's money then, never set against the card, or the card, and so the guest, was asked for it again."""
	from kamra.channel_payments import _guest_payments, card_paid_over, is_virtual_card_payment
	cards = {p.name for p in rows if is_virtual_card_payment(p)}
	if not cards or doc.folio_type != "Guest" or not doc.reservation:
		return set()
	res = frappe.get_doc("Reservation", doc.reservation)
	return cards if res.get("ota_collect") == "Virtual card" and card_paid_over(res, _guest_payments(res)) <= 0.005 else set()


def _over_on_its_card(doc, amount: float, mode: str, refund_of: str | None) -> float:
	"""What of a refund goes back to the platform's virtual card because it was
	charged more than it pays for: that is the card's, whatever the guest still owes
	(channel_payments.card_paid_over). 0 when a part of it would not go to the card."""
	from kamra.channel_payments import VIRTUAL_CARD, _guest_payments, card_paid_over, is_virtual_card_payment
	if doc.folio_type != "Guest" or not doc.reservation:
		return 0.0
	res = frappe.get_doc("Reservation", doc.reservation)
	if res.get("ota_collect") != VIRTUAL_CARD:
		return 0.0
	cards = {p.name for p in doc.payments if is_virtual_card_payment(p)}
	rows = [refund_of] if refund_of else [line for line, _part in _payments_given_back(doc, float(amount), mode)]
	return card_paid_over(res, _guest_payments(res)) if all(r in cards for r in rows) else 0.0


def _paid_in(doc, line: str | None, currency: str):
	"""The bill's payment `line`, when it was paid in `currency`."""
	return next((p for p in doc.payments if line and p.name == line
	             and flt(p.get("fx_amount")) > 0 and (p.currency or "").upper() == currency), None)


def _refund_fx(doc, line: str | None, part: float, currency: str) -> dict:
	"""{currency, fx_amount (negative), exchange_rate} of `part` (the hotel's
	currency) handed back in `currency`: what was paid in it goes back at its own
	rate, to the cent when it goes back whole; anything else, at today's rate."""
	from kamra.ledger import home_to_fx, payment_rate
	orig = _paid_in(doc, line, currency)
	rate = flt(orig.exchange_rate) if orig and flt(orig.exchange_rate) else payment_rate(doc.property, currency)["rate"]
	whole = orig and abs(flt(orig.amount) - part) < 0.005
	return {"currency": currency, "exchange_rate": rate,
	        "fx_amount": -(flt(orig.fx_amount) if whole else home_to_fx(part, rate))}


@frappe.whitelist()
@require_perm("Folio", "bill")
def refund_fx_preview(folio: str, amount: float, currency: str, mode: str = "Cash",
                      payment_row: str | None = None) -> dict:
	"""{currency, fx_amount (positive), last_kept}: what refund_folio_payment with the same
	arguments hands back in `currency` - the same split (refund_of, else
	_payments_given_back with the same mode) and _refund_fx per part, so the
	screen reads what is then recorded. `last_kept`: some of it goes at the hotel's rate and not at its
	payment's own, and that rate is the last one kept (ledger._rate_in_use). Writes nothing."""
	doc = frappe.get_doc("Folio", folio)
	from kamra.localization import default_currency, pack_for
	home = (frappe.get_cached_value("Property", doc.property, "currency")
	        or default_currency(pack_for(doc.property)))
	foreign = (currency or "").strip().upper()
	if not foreign or foreign == home or flt(amount) <= 0:
		return {"currency": foreign or home, "fx_amount": round(flt(amount), 2), "last_kept": False}
	if mode == "Cash":
		mode = "Foreign Cash"  # as _refund_folio_payment does before it splits
	parts = [(payment_row, float(amount))] if payment_row \
		else _payments_given_back(doc, float(amount), mode)
	from kamra.ledger import payment_rate
	own = [_paid_in(doc, line, foreign) for line, _part in parts]
	return {"currency": foreign,
	        "fx_amount": round(-sum(_refund_fx(doc, line, part, foreign)["fx_amount"]
	                                for line, part in parts), 2),
	        "last_kept": not all(p and flt(p.exchange_rate) for p in own)
	                     and bool(payment_rate(doc.property, foreign)["last_kept"])}


def _refund_folio_payment(folio: str, amount: float, mode: str, reason: str,
                          pin: str | None = None,
                          reason_code: str | None = None,
                          supervisor_pin: str | None = None,
                          ledger: str | None = None,
                          refund_of: str | None = None,
                          idempotency_key: str | None = None,
                          supervisor: str | None = None,
                          currency: str | None = None):
	"""The one refund writer (folio row, till, ledger). Not whitelisted:
	ledger lets a security-deposit refund release the Deposit ledger -
	callers that pass it have already checked the deposit's balance.

	A pre-arrival Advance still sitting in Deposit is refunded there too
	(#343), not onto Guest, and Reservation.advance_paid is reduced."""
	if float(amount) <= 0:
		frappe.throw(_("Refund amount must be positive."))
	if not (reason or "").strip() and not reason_code:
		frappe.throw(_("A refund reason is required."))
	_pin_guard(folio, pin)
	from kamra.group_money import settle_folio
	settle_folio(folio)
	doc = frappe.get_doc("Folio", folio)
	# but what the guest paid instead of the platform's virtual card, charged after they left: only who paid changes, not
	# what was invoiced (94A)
	if doc.status == "Closed" and not _card_left_on_bill(doc):
		frappe.throw(_("This folio is closed - refunds need a credit note "
		             "via allowance on a new folio."))
	from kamra.ledger import require_reason
	reason_text = require_reason(
		"Refund", reason_code, reason or "",
		supervisor_pin=supervisor_pin, property=doc.property)
	received = sum(float(p.amount or 0) for p in doc.payments
	               if float(p.amount or 0) > 0)
	refunded = -sum(float(p.amount or 0) for p in doc.payments
	                if float(p.amount or 0) < 0)
	if float(amount) > received - refunded + 0.005:
		from kamra.localization import money_text
		frappe.throw(_("Only {0} was collected on this folio - can't refund more than that.").format(
			money_text(doc.property, received - refunded)))
	# money goes back only when the guest is in credit; a guest who still
	# owes settles first. A security deposit release (ledger set) has its
	# own balance check in kamra.deposit.
	if not ledger:
		_refuse_more_than_due(doc, amount, mode, refund_of)
	# a security deposit release (ledger set) gives back money held for
	# this stay; every other cash refund is capped per cashier
	if mode in ("Cash", "Foreign Cash") and not ledger:
		_check_cash_refund_limit(doc.property, amount, supervisor, supervisor_pin)
	# Pre-arrival advance: release Deposit liability, not Guest (#343)
	release_advance = False
	if not ledger:
		ledger = _prearrival_advance_refund_ledger(doc)
		release_advance = ledger == "Deposit"
	from kamra.business_date import get_business_date
	from kamra.cashier import fx_note, record_cashier_txn, require_open_session
	bd = get_business_date(doc.property)
	from kamra.localization import default_currency, pack_for
	home = (frappe.get_cached_value("Property", doc.property, "currency")
	        or default_currency(pack_for(doc.property)))
	foreign = (currency or "").strip().upper()
	foreign = foreign if foreign and foreign != home else None
	if foreign and mode not in FX_PAYMENT_MODES:
		frappe.throw(_("Foreign currency is given back as Cash or Bank Transfer only."))
	if foreign and mode == "Cash":
		mode = "Foreign Cash"  # not the hotel's own cash, as when it was taken (add_folio_payment)
	elif mode == "Foreign Cash":
		mode = "Cash"  # no currency said: it goes back in the hotel's own
	sess = None
	try:
		sess = require_open_session(doc.property)
	except Exception:
		if "Kamra Agent" not in frappe.get_roles() and \
		   frappe.session.user != "Administrator":
			raise
	# a card refund keeps the card network (and last 4) of the payment it undoes, so the
	# by-network collections net out instead of showing Visa +100 and "Not recorded" -100
	def card_of(line):
		card_network = card_last4 = None
		orig = next((p for p in doc.payments if line and p.name == line and p.mode == "Card"), None)
		if mode == "Card" and orig:
			card_network, card_last4 = orig.get("card_network"), orig.get("card_last4")
		elif mode == "Card" and not line:
			# a refund no payment line explains: keep the network when every card payment on
			# the folio used the same one, otherwise leave it unrecorded rather than guess
			cards = [p for p in doc.payments if p.mode == "Card" and float(p.amount or 0) > 0]
			nets = {p.get("card_network") for p in cards}
			if cards and len(nets) == 1 and None not in nets and "" not in nets:
				last = cards[-1]
				card_network = last.get("card_network")
				card_last4 = last.get("card_last4") if len({p.get("card_last4") for p in cards}) == 1 else None
		return {"card_network": card_network, "card_last4": card_last4}

	# each payment it gives back has its own line (and its own receipt, where the
	# country gives one); a security deposit release is not a payment's
	parts = [(refund_of, float(amount))] if refund_of or (ledger and not release_advance) \
		else _payments_given_back(doc, float(amount), mode)
	cards = [card_of(line) for line, _part in parts]
	fx = [_refund_fx(doc, line, part, foreign) if foreign else {} for line, part in parts]
	rows = [doc.append("payments", {
		"posting_date": bd,
		"payment_kind": "Refund",
		"mode": mode,
		"amount": -part,
		"reference": str(reason_text)[:140],
		**card,
		"currency": home,
		**fx[i],
		"refund_of": line,
		"idempotency_key": None if i else idempotency_key,
	}) for i, ((line, part), card) in enumerate(zip(parts, cards))]
	from kamra.folio import _recalculate
	_recalculate(doc)
	doc.save(ignore_permissions=True)
	from kamra.webhooks import emit_payment
	for pay, card in zip(rows, cards):
		record_cashier_txn(
			doc.property, "Refund", mode, float(pay.amount),
			folio=doc.name, reference=str(reason_text)[:140], session=sess, **card,
			notes=fx_note(foreign, pay.fx_amount, pay.exchange_rate) if foreign else None)
		try:
			from kamra.ledger import record_payment_ledger
			record_payment_ledger(doc, pay.as_dict(), session=sess, ledger=ledger)
		except LOST:
			raise  # the whole transaction is gone, the refund included
		except Exception:
			from kamra.privacy import guest_traceback
			frappe.log_error(title="ledger refund write failed", message=guest_traceback(doc))
		emit_payment("folio.refunded", doc, pay)
		if ledger == "Deposit":  # a security deposit, or an advance still held
			emit_payment("deposit.refunded", doc, pay)
	if release_advance and doc.reservation and doc.folio_type != "Group":
		paid = float(frappe.db.get_value(
			"Reservation", doc.reservation, "advance_paid") or 0)
		frappe.db.set_value(
			"Reservation", doc.reservation, "advance_paid",
			max(0.0, round(paid - float(amount), 2)))
	if ledger != "Deposit":  # a deposit refund logs itself (kamra.deposit)
		from kamra.localization import money_text
		from kamra.savings import log_action
		log_action("folio_refund", "Folio", doc.name, doc.property,
		           rationale=f"Refund {money_text(doc.property, amount)} by {mode}: "
		                     f"{str(reason_text)[:100]}")
	elif release_advance:
		from kamra.localization import money_text
		from kamra.savings import log_action
		log_action("folio_refund", "Folio", doc.name, doc.property,
		           rationale=f"Advance refund {money_text(doc.property, amount)} "
		                     f"by {mode}: {str(reason_text)[:100]}")
	from kamra.group_deposit import money_went_out
	if money_went_out(doc.name):
		doc.reload()
	if doc.reservation:
		from kamra.channel_payments import follow_card
		if follow_card(doc.reservation):
			doc.reload()
	return {"ok": True, "balance": doc.balance, "refund": pay.name}


def _prearrival_advance_refund_ledger(doc) -> str | None:
	"""Deposit when a pre-arrival Advance is still held there; else None
	(record_payment_ledger defaults Refund → Guest). A cancelled stay too
	(HR-380): its advance never reached Guest unless a policy fee moved it
	(post_policy_fee), so giving it back releases Deposit and advance_paid."""
	if not doc.reservation:
		return None
	status = frappe.db.get_value("Reservation", doc.reservation, "status")
	if status not in ("Confirmed", "Held", "Pending Payment", "Waitlist", "Cancelled"):
		return None
	held = float(frappe.db.sql(
		"""SELECT COALESCE(SUM(credit - debit), 0)
		   FROM `tabFolio Ledger Entry`
		   WHERE folio = %s AND ledger = 'Deposit'""",
		(doc.name,))[0][0] or 0)
	return "Deposit" if held > 0 else None


@frappe.whitelist(methods=["POST"])
@require_perm("Reservation", "handle_stays")
@retry_lost_race(turn=stay_property)
def set_actual_times(reservation: str, actual_check_in: str | None = None,
                     actual_check_out: str | None = None):
	"""Correct the recorded arrival/departure moments - early check-ins
	and late checkouts should show what actually happened, not just when
	the button was pressed. Early/late charges stay explicit folio lines."""
	from frappe.utils import get_datetime
	updates = {}
	if actual_check_in:
		updates["actual_check_in"] = get_datetime(actual_check_in)
	if actual_check_out:
		updates["actual_check_out"] = get_datetime(actual_check_out)
	if not updates:
		frappe.throw(_("Nothing to update."))
	frappe.db.set_value("Reservation", reservation, updates)
	from kamra.savings import log_action
	res = frappe.db.get_value("Reservation", reservation,
	                          ["property", "guest_name"], as_dict=True)
	log_action("set_actual_times", "Reservation", reservation, res.property,
	           rationale=f"Actual times corrected for {res.guest_name}: "
	                     + ", ".join(f"{k}={v}" for k, v in updates.items()))
	return {"ok": True, **{k: str(v) for k, v in updates.items()}}


_FNB_WORDS = ("food", "dinner", "lunch", "breakfast", "meal", "restaurant",
              "f&b", "fnb", "beverage", "snack", "room service", "cafe",
              "kitchen", "buffet", "minibar", "mini bar")


def _check_charge_amount_and_tax(property: str, amount, gst_rate):
	"""A posted charge is a positive amount taxed at one of the country
	pack's rates. Reductions go through allowances and voids, not through a
	minus charge, and an unknown rate would put made-up tax on the bill."""
	try:
		amount = float(amount)
	except (TypeError, ValueError):
		frappe.throw(_("Charge amount must be a number."))
	if not math.isfinite(amount):
		frappe.throw(_("Charge amount must be a number."))
	if not amount > 0:
		frappe.throw(_("Charge amount must be more than zero. To reduce a "
		             "bill, post an allowance or void the charge."))
	from kamra.localization import pack_for
	allowed = [float(r) for r in pack_for(property).tax_rate_options(property)]
	if float(gst_rate or 0) not in allowed:
		frappe.throw(_("Tax rate {0}% is not allowed. Use one of: {1}.").format(
			f"{float(gst_rate or 0):g}",
			", ".join(f"{r:g}" for r in allowed)))


def _resolve_charge_gst(property: str, charge_type: str, description: str,
                        is_alcohol: int, provided: float, folio: str | None = None,
                        reservation: str | None = None, posting_date=None) -> float:
	"""The tax rate a charge actually carries, decided server-side so a caller
	(human or agent) cannot mis-tax it. Food & beverage uses the F&B rate from
	the localization pack; alcohol its own rate; a taxi with no rate the
	services rate; otherwise the given rate. With the bill it goes on
	(`folio`, the stay it is for and its date), an app's
	`kamra_charge_tax_rate` hook may then set the rate its tax rules give to
	what is charged to that stay's account - the rate the stay's tax invoice
	will carry, so the bill and the invoice add up."""
	rate = _hotel_charge_gst(property, charge_type, description, is_alcohol, provided)
	if not folio:
		return rate
	for path in frappe.get_hooks("kamra_charge_tax_rate") or []:
		rate = float(frappe.get_attr(path)(
			property=property, charge_type=charge_type, description=description,
			is_alcohol=is_alcohol, rate=rate, folio=folio,
			reservation=reservation, posting_date=posting_date))
	return rate


def _hotel_charge_gst(property: str, charge_type: str, description: str,
                      is_alcohol: int, provided: float) -> float:
	text = f"{charge_type} {description}".lower()
	if is_alcohol:
		return float(provided) if provided else 18.0
	if any(w in text for w in _FNB_WORDS):
		from kamra.folio import _fnb_gst
		return float(_fnb_gst(property))
	# a taxi is a taxable guest service: the desk form sends no rate
	if charge_type == "Taxi" and not provided:
		from kamra.localization import pack_for, services_tax_rate
		return services_tax_rate(pack_for(property), property)
	return float(provided or 0)


@frappe.whitelist()
@require_perm("Folio", "bill")
@retry_lost_race(turn=folio_property)
def void_folio_charge(folio: str, charge_row: str, reason: str = "",
                      pin: str | None = None,
                      reason_code: str | None = None,
                      supervisor_pin: str | None = None):
	"""Remove a wrong charge line from an open folio (the bill-correction
	path): the line stays and a signed reversal line with the reason and
	user follows it (folio.void_charge). PIN-guarded like other money
	actions for humans; agents are accountable through the action log."""
	_pin_guard(folio, pin)
	prop = frappe.db.get_value("Folio", folio, "property")
	from kamra.ledger import require_reason
	reason_text = require_reason(
		"Void", reason_code, reason or "",
		supervisor_pin=supervisor_pin, property=prop)
	from kamra.folio import void_charge
	from kamra.group_money import settle_folio
	out = void_charge(folio, charge_row, str(reason_text))
	settle_folio(folio)
	if reservation := frappe.db.get_value("Folio", folio, "reservation"):
		from kamra.channel_payments import follow_card, platform_fee_follows
		follow_card(reservation)  # a fee taken off a stay that ended
		platform_fee_follows(reservation)
		from kamra.payments import charge_voided
		charge_voided(folio)
	return out


# lines a correction may not touch: a room night and its levy change through
# the stay's rate (Kamra posts the rate adjustment), the rest are adjustments
_UNCORRECTABLE = ("Room", "Room Levy", "Rate Adjustment", "Allowance",
                  "Discount", "Opening Balance")


@frappe.whitelist(methods=["POST"])
@require_roles("Finance", "Front Desk", "Kamra Agent")
@bell_if_over("folio")
@retry_lost_race(turn=folio_property)
def correct_folio_charge(folio: str, charge_row: str, reason: str = "",
                         amount: float | None = None,
                         gst_rate: float | None = None,
                         charge_type: str | None = None,
                         description: str | None = None,
                         pin: str | None = None,
                         reason_code: str | None = None,
                         supervisor_pin: str | None = None,
                         idempotency_key: str | None = None):
	"""Correct a posted line on an open folio without editing it: a reversal
	of the original and a repost with the right amount, tax rate or charge
	type, both linked to the original (corrects_row). Same roles, PIN and
	Void reason codes as void_folio_charge. A retry with the same
	idempotency_key returns the first correction."""
	key = (idempotency_key or "").strip() or None
	frappe.db.get_value("Folio", folio, "name", for_update=True)
	doc = frappe.get_doc("Folio", folio)
	if key:
		done = [c for c in doc.charges if c.get("idempotency_key") == key]
		if done:
			if done[0].corrects_row != charge_row:
				frappe.throw(_("This idempotency_key was already used for "
				               "another correction."))
			return {"ok": True, "idempotent_replay": 1, "folio": doc.name,
			        "reversal": done[0].name,
			        "repost": [c for c in doc.charges if c.corrects_row == charge_row][-1].name,
			        "balance": doc.balance}
	_pin_guard(folio, pin)
	if doc.status == "Closed":
		frappe.throw(_("This folio is settled - issue a credit note, or "
		               "cancel the invoice first."))
	orig = next((c for c in doc.charges if c.name == charge_row), None)
	if not orig:
		frappe.throw(_("That charge line is not on this folio."))
	if orig.corrects_row:
		frappe.throw(_("This line is itself a correction. Correct the "
		               "reposted line instead."))
	if any(c.corrects_row == orig.name for c in doc.charges):
		frappe.throw(_("This line was already corrected. Correct the "
		               "reposted line instead."))
	if orig.charge_type in _UNCORRECTABLE or float(orig.amount or 0) <= 0:
		frappe.throw(_("A {0} line can't be corrected here. Room nights change "
		               "through the stay's rate; reverse an allowance or "
		               "discount with a charge.").format(_(orig.charge_type)))
	from kamra.folio import party_mark
	from kamra.ledger import _original_charge_entry, record_charge_ledger, require_reason
	reason_text = str(require_reason(
		"Void", reason_code, reason or "",
		supervisor_pin=supervisor_pin, property=doc.property))
	new_type = charge_type or orig.charge_type
	new_desc = (description or "").strip() or orig.description
	new_amount = float(orig.amount) if amount in (None, "") else float(amount)
	_refuse_opening_balance(new_type)
	if new_type in _UNCORRECTABLE:
		frappe.throw(_("A correction can't repost as {0}.").format(_(new_type)))
	is_alcohol = int(orig.is_alcohol or 0)
	if is_alcohol and doc.folio_type in ("Company", "Group"):
		frappe.throw(_("Alcohol cannot be billed to a company folio."))
	rate_in = float(orig.gst_rate or 0) if gst_rate in (None, "") else float(gst_rate)
	_check_charge_amount_and_tax(doc.property, new_amount, rate_in)
	from kamra.business_date import get_business_date
	bd = get_business_date(doc.property)
	new_rate = _resolve_charge_gst(doc.property, new_type, new_desc,
	                               is_alcohol, rate_in, folio=doc.name,
	                               reservation=orig.reservation or doc.reservation,
	                               posting_date=orig.stay_date or bd)
	if (new_type, new_desc, round(new_amount, 2), new_rate) == (
			orig.charge_type, orig.description, round(float(orig.amount), 2),
			float(orig.gst_rate or 0)):
		frappe.throw(_("Nothing to correct: the line already has these values."))
	common = {"posting_date": bd, "stay_date": orig.stay_date,
	          "reservation": orig.reservation, "is_alcohol": is_alcohol,
	          "corrects_row": orig.name, "idempotency_key": key, "qty": 1}
	# the reversal books back at the codes the original was posted with
	doc.append("charges", {
		**common, "charge_type": orig.charge_type,
		"transaction_code": orig.transaction_code, "gl_code": orig.gl_code,
		"description": f"Reversal: {orig.description}"[:140],
		"rate": -float(orig.amount), "amount": -float(orig.amount),
		"gst_rate": float(orig.gst_rate or 0),
	})
	doc.append("charges", {
		**common, "charge_type": new_type, "description": new_desc,
		"rate": new_amount, "amount": new_amount, "gst_rate": new_rate,
		"idempotency_key": party_mark(orig.idempotency_key) or key,
	})
	from kamra.folio import _recalculate
	_recalculate(doc)
	doc.save(ignore_permissions=True)
	rev, rep = doc.charges[-2], doc.charges[-1]
	first = _original_charge_entry(doc.name, orig.name)
	record_charge_ledger(doc, rev.as_dict(), reversal_of=first.name if first else None)
	record_charge_ledger(doc, rep.as_dict())
	from kamra.webhooks import emit_folio_posted
	emit_folio_posted(doc, rev)
	emit_folio_posted(doc, rep)
	from kamra.localization import money_text
	from kamra.savings import log_action
	log_action("correct_charge", "Folio", doc.name, doc.property,
	           rationale=f"Corrected {orig.charge_type} {orig.description} "
	                     f"{money_text(doc.property, orig.amount)} to {new_type} "
	                     f"{money_text(doc.property, new_amount)} at {new_rate:g}%: "
	                     f"{reason_text[:100]}",
	           before_snapshot={"row": orig.name, "charge_type": orig.charge_type,
	                            "amount": orig.amount, "gst_rate": orig.gst_rate},
	           after_snapshot={"reversal": rev.name, "repost": rep.name})
	from kamra.channel_payments import platform_fee_follows
	if platform_fee_follows(doc.reservation):
		doc.reload()
	return {"ok": True, "folio": doc.name, "reversal": rev.name,
	        "repost": rep.name, "balance": doc.balance}


@frappe.whitelist()
@require_perm("Folio", "bill")
@retry_lost_race(turn=stay_property)
def post_stay_charge(reservation: str, charge_type: str, description: str,
                     amount: float, gst_rate: float = 0, is_alcohol: int = 0,
                     idempotency_key: str | None = None):
	"""Post a charge to a stay letting the billing rules pick the folio -
	corporate room/meals land on the Company folio, alcohol and anything
	unruled lands on the guest. The agent-facing way to post charges.
	A retry with the same idempotency_key charges once."""
	res = frappe.get_doc("Reservation", reservation)
	if res.status not in ("Confirmed", "Checked In", "Checked Out"):
		frappe.throw(_("Reservation is not active."))
	key = (idempotency_key or "").strip() or None
	if landed := _charged_with_key(key, reservation=res.name):
		return {**frappe.db.get_value("Folio", landed, ["name as folio", "folio_type", "balance"], as_dict=True),
		        "idempotent_replay": 1}
	from kamra.folio import target_folio
	is_alcohol = 1 if int(is_alcohol or 0) else 0
	_refuse_discount_charge(charge_type)
	# check what the caller sent, not the rate the hotel picks below
	_check_charge_amount_and_tax(res.property, amount, gst_rate)
	# GST is decided by the hotel's tax rules, not by the caller's guess:
	# food & beverage carries the F&B rate (5% in India), not 12/18.
	gst_rate = _resolve_charge_gst(res.property, charge_type, description,
	                               is_alcohol, gst_rate)
	folio_name = target_folio(res, charge_type, is_alcohol)
	out = _post_folio_charge(folio_name, charge_type, description, amount,
	                         gst_rate, is_alcohol=is_alcohol,
	                         reservation=res.name, idempotency_key=key)
	return {"folio": folio_name, "folio_type": out.get("folio_type"),
	        "balance": out.get("balance")}


@frappe.whitelist()
@require_perm("Folio", "bill")
def set_billing_rules(company: str, rules):
	"""Replace a company's billing rules. rules = [{charge_type, pay_by}]."""
	if isinstance(rules, str):
		rules = frappe.parse_json(rules)
	doc = frappe.get_doc("Corporate Account", company)
	doc.set("billing_rules", [])
	for r in rules or []:
		doc.append("billing_rules", {
			"charge_type": r.get("charge_type"),
			"pay_by": r.get("pay_by") or "Company",
		})
	doc.save()
	return {"company": company, "rules": len(doc.billing_rules)}


@frappe.whitelist()
@require_perm("Folio", "bill")
def get_billing_rules(company: str):
	doc = frappe.get_doc("Corporate Account", company)
	return [{"charge_type": r.charge_type, "pay_by": r.pay_by}
	        for r in (doc.get("billing_rules") or [])]


@frappe.whitelist()
@require_perm("Folio", "bill")
def company_billing_default(company: str, property: str | None = None):
	"""What this company pays when it has no billing rules: the property's
	`default_company_billing` for a credit company, nothing otherwise.
	`charge_types` is None when every charge type (except liquor) is covered."""
	from kamra.folio import COMPANY_BILLING_DEFAULTS, default_company_billing
	if property:
		from kamra.crs import assert_property_access
		assert_property_access(property)
	doc = frappe.get_doc("Corporate Account", company)
	has_rules = bool(doc.get("billing_rules"))
	label = default_company_billing(property)
	covered = COMPANY_BILLING_DEFAULTS[label]
	return {
		"company": company,
		"credit_allowed": bool(doc.credit_allowed),
		"has_rules": has_rules,
		"default": label,
		"charge_types": None if covered is None else sorted(covered),
		"applies": bool(doc.credit_allowed) and not has_rules,
	}


def split_names(names) -> list[str]:
	"""Names from a list, or one string separated by ; , or new lines."""
	if isinstance(names, str):
		import re
		names = re.split(r"[;,\n]", names)
	out = []
	for n in names or []:
		n = (n or "").strip()[:140]
		if n and n.lower() not in {x.lower() for x in out}:
			out.append(n)
	return out


@frappe.whitelist(methods=["POST"])
@require_perm("Reservation", "handle_stays")
@retry_lost_race(turn=stay_property)
def add_occupant_names(reservation: str, names):
	"""Add the other people staying to the stay's occupant register by name
	(at booking, before anyone's ID is seen). Names already on the register
	are left as they are; age and ID are filled at check-in."""
	from kamra.localization import likely_nationality, pack_for

	doc = frappe.get_doc("Reservation", reservation)
	nationality = likely_nationality(pack_for(doc.property))
	have = {(o.full_name or "").strip().lower() for o in doc.get("occupants") or []}
	have.add((doc.guest_name or "").strip().lower())
	added = 0
	for n in split_names(names)[:20]:
		if n.lower() not in have:
			doc.append("occupants", {"full_name": n, "nationality": nationality})
			have.add(n.lower())
			added += 1
	if added:
		doc.save(ignore_permissions=True)
	return {"reservation": reservation, "added": added}


@frappe.whitelist()
@require_perm("Reservation", "handle_stays")
@retry_lost_race(turn=stay_property)
def update_occupants(reservation: str, occupants):
	"""Replace the stay's occupant register.
	occupants = [{full_name, age, date_of_birth, gender, nationality, id_type,
	              id_number, phone, arrived_at, left_at}]
	Guests sharing a room can arrive and leave at different times: see
	_occupant_times for how arrived_at / left_at are kept.
	A child keeps name and age only: no phone, and ID details only where the
	country's register needs them (see localization.minor_id_kept)."""
	if isinstance(occupants, str):
		occupants = frappe.parse_json(occupants)
	doc = frappe.get_doc("Reservation", reservation)
	from kamra.localization import (
		is_minor,
		likely_nationality,
		minor_id_kept,
		pack_for,
		store_id_number,
		validate_id_type,
	)
	pack = pack_for(doc.property)
	default_nat = likely_nationality(pack)
	# scans survive edits even when the client sends stale rows: carry the
	# stored id_file for any row that comes back without one
	existing_scans = {o.name: o.get("id_file")
	                  for o in (doc.get("occupants") or [])}
	existing_types = {o.name: o.get("id_type")
	                  for o in (doc.get("occupants") or [])}
	stated_ages = {o.name: o.get("guest_stated_age")
	               for o in (doc.get("occupants") or [])}
	existing_photos = {o.name: o.get("photo")
	                   for o in (doc.get("occupants") or [])}
	carried = ("full_name", "age", "date_of_birth", "gender", "nationality", "id_type", "id_number", "phone")
	# what a country's app keeps of the person on the row and this list does not show
	added = [df.fieldname for df in frappe.get_meta("Stay Occupant").get_custom_fields()]
	kept_rows = {o.name: o for o in (doc.get("occupants") or [])}
	# by name, only a row the client did not send back: two people may share a name
	sent_rows = {o.get("row") for o in occupants or []}
	kept_by_name = {(o.full_name or "").strip().casefold(): o for o in (doc.get("occupants") or []) if o.name not in sent_rows}
	existing_rows = {o.name: {k: o.get(k) for k in carried}
	                 for o in (doc.get("occupants") or [])}
	# who arrived (or left) when: kept for rows the client sends back without
	# it; a guest added to a stay already in house arrived now
	existing_times = {o.name: (o.get("arrived_at"), o.get("left_at"))
	                  for o in (doc.get("occupants") or [])}
	# a client that replaces the list without row ids (an agent) still
	# keeps each guest's times: match by name
	times_by_name = {(o.full_name or "").strip().casefold(): existing_times[o.name]
	                 for o in (doc.get("occupants") or [])}
	# and so does the mark of a row the guest listed in online check-in
	listed_online = {o.name: o.get("from_precheckin") for o in (doc.get("occupants") or [])}
	online_by_name = {(o.full_name or "").strip().casefold(): o.get("from_precheckin")
	                  for o in (doc.get("occupants") or [])}
	in_house_now = now_datetime().replace(microsecond=0) \
		if doc.status == "Checked In" else None
	doc.set("occupants", [])
	stale_scans, minors_trimmed = [], 0
	for o in occupants or []:
		# a saved row keeps what the client left out, and the stored ID
		# number when the client only has the masked one (check-in shows it so)
		prev = existing_rows.get(o.get("row")) or {}
		birth_sent = o.get("date_of_birth")
		o = {**prev, **{k: v for k, v in o.items() if v is not None}}
		if not prev and o.get("id_file") and o["id_file"] not in existing_scans.values():
			# an ID replaced or deleted since: saving it would leave the row pointing at nothing, and drop the new one
			frappe.throw(_("The guest list changed since you opened it. Reload and save again."))
		stored = store_id_number(pack, o.get("id_type"), o.get("id_number"))
		if stored is not None:
			o["id_number"] = stored
		elif "•" in str(o.get("id_number") or ""):
			if not prev:
				# a masked number for a row that is gone: saving it would wipe the ID
				frappe.throw(_("The guest list changed since you opened it. Reload and save again."))
			o["id_number"] = prev.get("id_number") or ""
		if not (o.get("full_name") or "").strip():
			continue
		typed_name = o["full_name"].strip().casefold()
		was = kept_rows.get(o.get("row")) or kept_by_name.get(typed_name)
		# a row written over with somebody else keeps nothing of who was there
		if was and (was.full_name or "").strip().casefold() != typed_name \
				and not (o.get("id_number") and o["id_number"] == was.id_number):
			# the date that was there, sent back by a screen that does not show it, is not theirs
			if birth_sent is None or str(birth_sent)[:10] == str(was.date_of_birth or ""):
				o["date_of_birth"] = None
			was = None
		nationality = o.get("nationality") or default_nat
		row = {
			"full_name": o["full_name"].strip(),
			"age": o.get("age") or None,
			"date_of_birth": o.get("date_of_birth") or (was.get("date_of_birth") if was and birth_sent is None else None),
			"gender": o.get("gender") or "",
			"nationality": nationality,
			"id_type": o.get("id_type") or "",
			"id_number": (o.get("id_number") or "").strip(),
			"phone": o.get("phone") or "",
			# an uploaded ID survives a register edit, and one deleted meanwhile does not come back with it
			"id_file": (existing_scans[o["row"]] if o.get("row") in existing_scans else o.get("id_file")) or None,
			"guest_stated_age": stated_ages.get(o.get("row")) or None,
			"photo": existing_photos.get(o.get("row")) or None,
			"from_precheckin": listed_online[o["row"]] if o.get("row") in listed_online
			                   else online_by_name.get(o["full_name"].strip().casefold()) or 0,
		}
		if was:
			row.update({field: was.get(field) for field in added})
		row.update(_occupant_times(
			o, existing_times.get(o.get("row"))
			or times_by_name.get(row["full_name"].casefold()), in_house_now))
		if is_minor(pack, row["age"]):
			# a child's phone is never needed; ID only where the register asks
			trim = {"phone": ""} if minor_id_kept(pack, nationality) else \
			       {"phone": "", "id_type": "", "id_number": "", "id_file": None}
			if any(row[k] for k in trim):
				minors_trimmed += 1
				if row["id_file"] and "id_file" in trim:
					stale_scans.append(row["id_file"])
			row.update(trim)
		if row["id_type"] and row["id_type"] != existing_types.get(o.get("row")):
			validate_id_type(doc.property, row["id_type"])
		doc.append("occupants", row)
	doc.save(ignore_permissions=True)
	# a row taken off the register takes its ID scan and photo with it
	kept = {o.get("id_file") for o in doc.occupants} | {o.get("photo") for o in doc.occupants}
	stale_scans += [url for url in list(existing_scans.values()) + list(existing_photos.values())
	                if url and url not in kept]
	if stale_scans:
		from kamra.privacy import _delete_files
		for url in set(stale_scans):
			_delete_files("Reservation", reservation, url=url)
	return {"reservation": reservation, "occupants": len(doc.occupants),
	        "minors_trimmed": minors_trimmed,
	        "rows": [
	            {"row": o.name, "full_name": o.full_name, "age": o.age or None,
	             "date_of_birth": str(o.date_of_birth or "") or None,
	             "gender": o.gender, "nationality": o.nationality,
	             "id_type": o.id_type, "id_number": o.id_number,
	             "phone": o.phone, "id_file": o.get("id_file"),
	             "photo": o.get("photo"),
	             "arrived_at": _dt(o.get("arrived_at")),
	             "left_at": _dt(o.get("left_at"))}
	            for o in doc.occupants]}


def _dt(v) -> str | None:
	return str(v)[:19] if v else None


def _occupant_times(o: dict, existing, in_house_now) -> dict:
	"""arrived_at / left_at for one register row. A value the client sends
	wins (the desk's "arrived now", or a corrected time; an empty one clears
	it); a row sent back without the key keeps what it had; a new row on a
	stay already in house arrived now."""
	had_in, had_out = existing or (None, None)
	out = {}
	for key, had in (("arrived_at", had_in), ("left_at", had_out)):
		out[key] = (get_datetime(o[key]) if o.get(key) else None) if key in o else had
	if out["arrived_at"] is None and existing is None:
		out["arrived_at"] = in_house_now
	if out["arrived_at"] and out["left_at"] and out["left_at"] < out["arrived_at"]:
		frappe.throw(_("{0} cannot leave before they arrived.").format(
			o.get("full_name") or _("A guest")))
	return out


@frappe.whitelist()
@require_perm("Folio", "bill")
@retry_lost_race(turn=stay_property)
def split_folio(reservation: str, folio_type: str = "Extra"):
	from kamra.folio import split_folio as _split
	return {"folio": _split(reservation, folio_type)}


@frappe.whitelist(methods=["POST"])
@require_perm("Folio", "bill")
@retry_lost_race(turn=folio_property)
def delete_folio(folio: str):
	"""Remove an empty split/extra folio created by mistake.

	Guards: never the primary Guest folio, and only when it carries no
	charges and no payments - money is never dropped this way.
	"""
	doc = frappe.get_doc("Folio", folio)
	if doc.folio_type == "Guest":
		frappe.throw(_("The primary guest folio can't be deleted."))
	if doc.get("charges") or doc.get("payments"):
		frappe.throw(
			_("This folio has charges or payments - move them to another folio first.")
		)
	if doc.docstatus == 1:
		doc.cancel()
	frappe.delete_doc("Folio", folio, ignore_permissions=True, force=True)
	return {"deleted": folio}


@frappe.whitelist()
@require_perm("Folio", "bill")
@retry_lost_race(turn=property_of("Folio", "from_folio"))
def transfer_folio_charge(from_folio: str, charge_row: str, to_folio: str):
	from kamra.folio import transfer_charge
	transfer_charge(from_folio, charge_row, to_folio)
	from kamra.savings import log_action
	log_action("transfer_charge", "Folio", to_folio,
	           rationale=f"Moved charge {charge_row} {from_folio} → {to_folio}")
	return {"ok": True}


@frappe.whitelist()
@require_perm("Folio", "bill")
@retry_lost_race(turn=property_of("Folio", "from_folio"))
def transfer_folio_charges(from_folio: str, charge_rows, to_folio: str | None = None,
                           to_company: int = 0, to_reservation: str | None = None,
                           reason: str | None = None,
                           idempotency_key: str | None = None):
	"""Move charge lines off one open folio, ledger and all. Give one target:
	to_folio (another folio of the same stay or group), to_company=1 (the
	stay's Company folio, opened if needed) or to_reservation (the open Guest
	folio of another in-house stay here; Finance or Hotel Admin, with a
	reason). A retry with the same idempotency_key returns the first move."""
	if isinstance(charge_rows, str):
		charge_rows = frappe.parse_json(charge_rows)
	charge_rows = list(dict.fromkeys(charge_rows or []))
	if not charge_rows:
		frappe.throw(_("Pick the charges to move."))
	key = (idempotency_key or "").strip() or None
	frappe.db.get_value("Folio", from_folio, "name", for_update=True)
	if key:
		done = frappe.get_all("Folio Charge", pluck="parent", filters={
			"parenttype": "Folio", "idempotency_key": key})
		if done:
			return {"ok": True, "idempotent_replay": 1, "moved": len(done),
			        "to_folio": done[0]}
	if sum((bool(to_folio), bool(cint(to_company)), bool(to_reservation))) != 1:
		frappe.throw(_("Give one target: to_folio, to_company or to_reservation."))
	from kamra.folio import _assert_same_stay, move_charges, open_company_folio
	src = frappe.get_doc("Folio", from_folio)
	new_res = None
	if to_folio:
		dst = frappe.get_doc("Folio", to_folio)
		_assert_same_stay(src, dst)
	elif cint(to_company):
		res = src.reservation and frappe.get_doc("Reservation", src.reservation)
		if not res or not res.company:
			frappe.throw(_("This stay bills to no company. Set one with "
			               "change_stay_company first."))
		dst = frappe.get_doc("Folio", open_company_folio(res))
	else:
		if not (set(frappe.get_roles()) & {"Finance", "Hotel Admin", "System Manager"}) \
				and frappe.session.user != "Administrator":
			frappe.throw(_("Moving charges to another stay needs Finance or "
			               "Hotel Admin."), frappe.PermissionError)
		if not (reason or "").strip():
			frappe.throw(_("Give a reason to move charges to another stay."))
		res = frappe.db.get_value("Reservation", to_reservation,
		                          ["name", "property", "status"], as_dict=True)
		if not res or res.property != src.property:
			frappe.throw(_("That stay is not at this property."))
		if res.status != "Checked In":
			frappe.throw(_("Charges move only to a stay that is checked in."))
		if res.name == src.reservation:
			frappe.throw(_("That is the same stay. Use to_folio."))
		target = frappe.db.get_value("Folio", {
			"reservation": res.name, "folio_type": "Guest", "status": "Open"})
		if not target:
			frappe.throw(_("That stay has no open guest folio."))
		dst = frappe.get_doc("Folio", target)
		new_res = res.name
	if dst.name == src.name:
		frappe.throw(_("Pick a different folio to move the charges to."))
	moved = move_charges(src, dst, charge_rows, reservation=new_res, key=key)
	from kamra.savings import log_action
	log_action("transfer_charges", "Folio", dst.name, src.property,
	           rationale=f"Moved {len(moved)} charges {src.name} → {dst.name}"
	                     + (f": {reason.strip()}" if (reason or "").strip() else ""))
	return {"ok": True, "moved": len(moved), "to_folio": dst.name}


@frappe.whitelist()
@require_perm("Folio", "bill")
@retry_lost_race(turn=property_of("Folio", "from_folio"))
def split_folio_charge(from_folio: str, charge_row: str, to_folio: str,
                       percent: float | None = None,
                       amount: float | None = None):
	"""Split one charge line between two folios - by percent or amount."""
	from kamra.folio import split_charge
	out = split_charge(from_folio, charge_row, to_folio,
	                   percent=float(percent) if percent else None,
	                   amount=float(amount) if amount else None)
	from kamra.savings import log_action
	from kamra.localization import money_text
	log_action("split_charge", "Folio", to_folio,
	           rationale=f"Split {money_text(frappe.db.get_value('Folio', to_folio, 'property'), out['moved'])} of {charge_row} "
	                     f"{from_folio} → {to_folio}")
	return out


@frappe.whitelist(methods=["POST"])
@require_perm("Folio", "bill")
@retry_lost_race(turn=stay_property)
def open_guest_bills(reservation: str, names=None):
	"""A separate bill for each guest sharing the room: one Extra folio per
	other occupant (or per name given), invoiced in that guest's name. The
	main guest keeps the Guest folio."""
	if isinstance(names, str):
		names = frappe.parse_json(names) if names.strip().startswith("[") \
			else [n for n in names.split(",")]
	from kamra.folio import open_guest_bills as _open
	out = _open(reservation, names)
	from kamra.savings import log_action
	log_action("open_guest_bills", "Reservation", reservation,
	           frappe.db.get_value("Reservation", reservation, "property"),
	           rationale="Separate bills for " + ", ".join(b["name"] for b in out))
	return {"bills": out}


@frappe.whitelist(methods=["POST"])
@require_perm("Folio", "bill")
@retry_lost_race(turn=property_of("Folio", "from_folio"))
def share_folio_charges(from_folio: str, charge_rows, to_folios,
                        shares=None):
	"""Share charge lines (room nights) between the guests' bills: evenly,
	or by a percent per other bill (`shares`); the source keeps the rest."""
	charge_rows, to_folios, shares = (
		frappe.parse_json(v) if isinstance(v, str) else v
		for v in (charge_rows, to_folios, shares))
	from kamra.folio import share_charges
	out = share_charges(from_folio, charge_rows or [], to_folios or [],
	                    shares or None)
	from kamra.savings import log_action
	log_action("split_charge", "Folio", from_folio,
	           rationale=f"Shared {out['lines']} charges from {from_folio} "
	                     f"with {', '.join(to_folios)}")
	return out


@frappe.whitelist(methods=["POST"])
@require_perm("Folio", "bill")
@retry_lost_race(turn=stay_property)
def change_stay_company(reservation: str, reason: str,
                        company: str | None = None, move: str = "rules",
                        override_reason: str | None = None):
	"""Change (or remove) the company a stay bills to, mid-stay or at
	check-out. Charges posted from now on route by the new company's
	billing rules. Charges already posted move too: `move="rules"` puts
	each line where the new company's rules send it (company bill or the
	guest's), `move="guest"` sends everything on the company bill back to
	the guest. Refused once a bill was issued to the old company. Credit
	control runs for the new company. The rate stays as booked; who and
	why go on the record. An open payment link for more than the guest is now
	left to pay is annulled (`link_notice`). A booking still waiting for its
	payment is confirmed when the company takes all of it on credit: there is
	no money to wait for."""
	from kamra.credit import credit_applies, enforce_company_credit
	from kamra.folio import open_company_folio, own_company_pays, transfer_charges
	res = frappe.get_doc("Reservation", reservation)
	if res.status in ("Checked Out", "Cancelled", "No Show"):
		frappe.throw(_("This stay is {0}; its company can't change now.").format(
			_(res.status, context="reservation status").lower()))
	if not (reason or "").strip():
		frappe.throw(_("Say why the company changes - it goes on the record."))
	if move not in ("rules", "guest"):
		frappe.throw(_("move must be rules or guest."))
	company = (company or "").strip() or None
	old = res.company or None
	if company == old:
		frappe.throw(_("The stay already bills to that company."))
	if company and not frappe.db.exists("Corporate Account",
	                                    {"name": company, "disabled": 0}):
		frappe.throw(_("Pick an active company."))
	company_folios = frappe.get_all(
		"Folio", filters={"reservation": res.name, "folio_type": "Company"},
		fields=["name", "status", "invoice_number", "payments_total"])
	for f in company_folios:
		if f.status == "Closed":
			frappe.throw(_("Invoice {0} was already issued to the old company. "
			               "Cancel that invoice first, then change the company.")
			             .format(f.invoice_number or f.name))
		if flt(f.payments_total):
			frappe.throw(_("The company bill {0} already has payments or was "
			               "moved to the city ledger. Settle that with the old "
			               "company first.").format(f.name))
	booking_type = res.booking_type
	if company and booking_type == "Individual":
		booking_type = "Corporate"
	elif not company and booking_type == "Corporate":
		booking_type = "Individual"
	# db_set, not save: a company change must not re-price the stay
	res.db_set({"company": company, "booking_type": booking_type})

	def company_pays(c) -> bool:
		return not c.is_alcohol and own_company_pays(res, c.charge_type)

	moved = 0
	guest = frappe.db.get_value(
		"Folio", {"reservation": res.name, "folio_type": "Guest",
		          "status": "Open"})
	for f in company_folios:
		doc = frappe.get_doc("Folio", f.name)
		# rules: an allowance stays with the bill it wrote down
		back = [c.name for c in doc.charges
		        if move == "guest" or not company
		        or (c.charge_type != "Allowance" and not company_pays(c))]
		# an allowance wrote down the charges on this bill and has no link to
		# one line: it follows the charges that leave, in proportion
		allowances = [c for c in doc.charges
		              if c.charge_type == "Allowance" and c.name not in back]
		out_total = sum(flt(c.amount) for c in doc.charges if c.name in back)
		kept_total = sum(flt(c.amount) for c in doc.charges
		                 if c.charge_type != "Allowance" and c.name not in back)
		if allowances and out_total > 0 and kept_total <= 0:
			back += [c.name for c in allowances]
			allowances = []
		if back:
			if not guest:
				frappe.throw(_("The guest has no open folio to take these charges."))
			transfer_charges(doc.name, back, guest)
			moved += len(back)
		if out_total > 0:
			from kamra.folio import split_charge
			share = out_total / (out_total + kept_total)
			for a in allowances:
				part = round(abs(flt(a.amount)) * share, 2)
				if 0 < part < abs(flt(a.amount)):
					split_charge(doc.name, a.name, guest, amount=part, credit=True)
					moved += 1
	# a group stay's routing is the group's: only its own company bill moves
	if move == "rules" and company and guest and not res.get("group_booking"):
		gdoc = frappe.get_doc("Folio", guest)
		inbound = [c.name for c in gdoc.charges
		           if c.charge_type != "Allowance" and company_pays(c)]
		if inbound:
			transfer_charges(guest, inbound, open_company_folio(res))
			moved += len(inbound)
	credit = None
	if company and credit_applies(company):
		cf = frappe.db.get_value("Folio", {"reservation": res.name,
		                                   "folio_type": "Company",
		                                   "status": "Open"},
		                         ["name", "balance"], as_dict=True)
		credit = enforce_company_credit(
			company, res.property, flt(cf.balance) if cf else 0,
			override_reason=override_reason, context=_("company change"),
			reference_doctype="Reservation", reference_name=res.name,
			exclude_folios=[cf.name] if cf else None)
	from kamra.savings import log_action

	def label(c):
		return (frappe.db.get_value("Corporate Account", c, "company_name") or c) \
			if c else "no company"
	log_action("change_company", "Reservation", res.name, res.property,
	           rationale=f"Company {label(old)} -> {label(company)}: "
	                     f"{reason.strip()[:300]}. {moved} charge lines moved.",
	           channel=agent_channel() or "Desk",
	           before_snapshot={"company": old},
	           after_snapshot={"company": company, "move": move, "moved": moved})
	from kamra.localization import stay_company_changed
	stay_company_changed(res.name)
	if company and res.status in ("Pending Payment", "Held"):
		from kamra.folio import company_takes
		if company_takes(res.name) > 0 and flt(stay_due(res.name)) < 0.005:
			confirm_pending_reservation(res.name)
	# last, because the gateway cannot be rolled back
	from kamra.payments import annul_outdated_links
	links = annul_outdated_links(frappe.get_doc("Reservation", res.name), res.amount_after_tax,
	                             refuse=True, company_pays=True)
	return {"ok": True, "reservation": res.name, "company": company,
	        "previous_company": old, "moved": moved, "link_notice": links["notice"],
	        "credit_warning": (credit or {}).get("warning")}


_FOLIO_LIST_FIELDS = ["name", "folio_type", "status", "invoice_number",
                      "grand_total", "payments_total", "balance",
                      "bill_to_name"]


@frappe.whitelist()
@require_perm("Folio", "bill")
def reservation_folios(reservation: str):
	"""All folios of a stay (guest + splits) with balances - plus the
	group master folio when the stay belongs to a group, so charges can
	be moved between a guest's bill and the company's consolidated one."""
	from kamra.folio import _company_pays
	rows = frappe.get_all(
		"Folio",
		filters={"reservation": reservation},
		fields=_FOLIO_LIST_FIELDS,
		order_by="creation asc",
	)
	stay_company, group, prop = frappe.db.get_value(
		"Reservation", reservation, ["company", "group_booking", "property"]) or (None, None, None)
	if group:
		seen = {r.name for r in rows}
		rows += [m for m in frappe.get_all(
			"Folio",
			filters={"group_booking": group, "folio_type": "Group"},
			fields=_FOLIO_LIST_FIELDS,
		) if m.name not in seen]
	# name the company each company bill goes to, as get_folio bills it: a
	# group member billed to its own company also sees the group's bill
	group_company, main = (frappe.db.get_value(
		"Group Booking", group, ["company", "master_reservation"]) if group else None) or (None, None)
	for r in rows:
		if r.folio_type == "Company":
			r["company"] = stay_company
		elif r.folio_type == "Group":
			r["company"] = group_company or stay_company
			# what is paid here pays every room (kamra.group_deposit)
			r["pays_rooms"] = not main and not (group_company and _company_pays(group_company, "Room", prop))
	return rows


@frappe.whitelist()
@require_perm("Group Booking", "bill_group")
@retry_lost_race(turn=property_of("Group Booking", "group_booking"))
def group_master_folio(group_booking: str):
	"""Get-or-create the group's consolidated company folio."""
	from kamra.folio import open_group_folio
	return {"folio": open_group_folio(group_booking)}


@frappe.whitelist()
@require_perm("Group Booking", "bill_group")
def group_folios(group_booking: str):
	"""The whole group's billing picture: the master folio plus every
	member reservation's folios, with balances."""
	master = frappe.get_all(
		"Folio", filters={"group_booking": group_booking,
		                  "folio_type": "Group"},
		fields=_FOLIO_LIST_FIELDS)
	members = frappe.get_all(
		"Reservation",
		filters={"group_booking": group_booking},
		fields=["name", "guest_name", "room", "status"],
		order_by="creation asc")
	for m in members:
		m["folios"] = [f for f in frappe.get_all(
			"Folio", filters={"reservation": m.name},
			fields=_FOLIO_LIST_FIELDS) if f.folio_type != "Group"]
	return {"master": master[0] if master else None, "members": members}


@frappe.whitelist(methods=["POST"])
@require_perm("Group Booking", "manage_group")
@retry_lost_race(turn=property_of("Group Booking", "group_booking"))
def set_group_master(group_booking: str, reservation: str):
	"""Make this room the group's main room: its guest pays for the group.
	An open group bill moves with it (re-anchored to the new main room), and the
	nights already on the bills of those in house go to it."""
	gb = frappe.get_doc("Group Booking", group_booking)
	from kamra.authz import assert_property_access
	assert_property_access(gb.property)
	if frappe.db.get_value("Reservation", reservation, "group_booking") != gb.name:
		frappe.throw(_("That reservation is not part of this group."))
	updates = {"master_reservation": reservation}
	if not gb.get("master_pays") or gb.master_pays.startswith("Nothing"):
		updates["master_pays"] = "Room only"
	updates["bill_pays_rooms"] = 0  # the main room says who pays now
	gb.db_set(updates)
	bill = frappe.db.get_value(
		"Folio", {"group_booking": gb.name, "folio_type": "Group",
		          "status": "Open"})
	if bill:
		frappe.db.set_value("Folio", bill, {
			"reservation": reservation,
			"guest": frappe.db.get_value("Reservation", reservation, "guest")})
	from kamra.group_deposit import bring_nights
	from kamra.group_money import settle
	bring_nights(gb.name)
	settle(gb.name)
	from kamra.savings import log_action
	log_action("group_master", "Group Booking", gb.name, gb.property,
	           rationale=f"Main room set to {reservation}")
	return {"ok": True, "master_reservation": reservation, "master_folio": bill}


@frappe.whitelist(methods=["POST"])
@require_perm("Reservation", "plan_stays")
@retry_lost_race(turn=stay_property)
def set_pays_own_charges(reservation: str, value: int = 1):
	"""Opt a group room out of the main room's bill (or back in). Affects new
	charges only; move lines already posted with transfer_folio_charges."""
	res = frappe.get_doc("Reservation", reservation)
	from kamra.authz import assert_property_access
	assert_property_access(res.property)
	if not res.get("group_booking"):
		frappe.throw(_("Only a room of a group booking can pay its own charges."))
	value = 1 if int(value or 0) else 0
	res.db_set("pays_own_charges", value)
	from kamra.group_money import settle
	settle(res.group_booking)
	return {"ok": True, "reservation": res.name, "pays_own_charges": value}


def _what_the_company_pays(company: str | None, property: str) -> dict:
	"""What the group's page says of its company: whether the rooms go to its
	account (its rules say so and it has credit), and whether it pays any extras."""
	from kamra.folio import _ROOM_CHARGES, _company_pays
	if not company:
		return {"company_pays_rooms": False, "company_on_credit": False, "company_pays_extras": False}
	kinds = frappe.get_meta("Folio Charge").get_options("charge_type").split("\n")
	return {
		"company_pays_rooms": _company_pays(company, "Room", property),
		"company_on_credit": bool(frappe.db.get_value("Corporate Account", company, "credit_allowed")),
		"company_pays_extras": any(_company_pays(company, k, property) for k in kinds if k and k not in _ROOM_CHARGES),
	}


def _company_part_of_bill(folio: str | None) -> float:
	"""What the group's company takes on credit of the balance of its bill
	(ledger.company_part_of); the rest is the guests' to pay."""
	from kamra.ledger import company_part_of
	bill = folio and frappe.db.get_value("Folio", folio, [
		"name", "folio_type", "group_booking", "reservation", "balance"], as_dict=True)
	return round(company_part_of(bill)[1], 2) if bill and flt(bill.balance) > 0 else 0.0


@frappe.whitelist(methods=["POST"])
@require_perm("Group Booking", "bill_group")
@retry_lost_race(turn=property_of("Group Booking", "group_booking"))
def settle_group_bill(group_booking: str, mode: str | None = None,
                      amount: float | None = None, to_city_ledger: int = 0,
                      reference: str | None = None, pin: str | None = None,
                      credit_override_reason: str | None = None,
                      card_network: str | None = None,
                      card_last4: str | None = None):
	"""Settle the group's master bill: take a payment on it (`mode`, and
	`amount`, default the balance less what a company on credit pays of it) or,
	for a group whose company has credit, move the balance to the city ledger:
	refused while part of it is the guests' to pay (ledger._refuse_guests_part).
	The bill closes (and is invoiced) once nothing is left on it. Allowed while
	rooms are still in house: the reply warns, and their later charges open a new
	group bill."""
	gb = frappe.get_doc("Group Booking", group_booking)
	from kamra.authz import assert_property_access
	assert_property_access(gb.property)
	folio = frappe.db.get_value(
		"Folio", {"group_booking": gb.name, "folio_type": "Group",
		          "status": "Open"})
	if not folio:
		frappe.throw(_("This group has no open group bill."))
	balance = round(flt(frappe.db.get_value("Folio", folio, "balance")), 2)
	if int(to_city_ledger or 0):
		if not gb.company:
			frappe.throw(_("Only a company group can go to the city ledger."))
		from kamra.ledger import city_ledger_transfer
		city_ledger_transfer(folio, gb.company, pin=pin,
		                     credit_override_reason=credit_override_reason)
	elif balance > 0:
		if not mode:
			frappe.throw(_("Choose how the group bill is paid."))
		# the company's part is not the guests' to pay, unless the whole bill is
		part = _company_part_of_bill(folio)
		add_folio_payment(folio, mode, flt(amount) or (round(balance - part, 2) if balance - part > 0.009 else balance),
		                  reference=reference, pin=pin,
		                  card_network=card_network, card_last4=card_last4)
	balance = round(flt(frappe.db.get_value("Folio", folio, "balance")), 2)
	out = {"folio": folio, "balance": balance, "closed": False}
	if abs(balance) <= 0.009:
		out["invoice_number"] = close_folio(folio, pin=pin)["invoice_number"]
		out["closed"] = True
	in_house = frappe.db.count("Reservation", {"group_booking": gb.name,
	                                           "status": "Checked In"})
	if in_house and out["closed"]:
		out["warning"] = _("{0} room(s) of the group are still in house. "
		                   "Their new charges open a new group bill.").format(in_house)
	return out


@frappe.whitelist()
@require_perm("Folio", "bill")
@retry_lost_race
def close_folio(folio: str, pin: str | None = None):
	"""Close a settled folio and issue its invoice number.

	The Guest folio of a stay that is still checked in stays open, so
	tonight's charges and the night audit have a bill to post to. Invoice
	what is already paid with part_settle_folio (Settle & continue stay).
	Any other folio, including a company folio, can still close while the
	guest is in house.
	"""
	_pin_guard(folio, pin)
	row = frappe.db.get_value(
		"Folio", folio, ["property", "folio_type", "reservation", "status"], as_dict=True)
	prop = row.property if row else None
	# closing an in-house guest's own bill leaves nothing open for tonight's
	# charges, and the night audit then fails on the frozen bill
	if row and row.status != "Closed" and (row.folio_type or "Guest") == "Guest" \
			and row.reservation and frappe.db.get_value(
				"Reservation", row.reservation, "status") == "Checked In":
		frappe.throw(_("The guest is still in house, so their bill stays open for "
		               "tonight's charges. To invoice what is paid so far, use "
		               "Settle & continue stay."))
	try:
		from kamra.cashier import require_open_session
		require_open_session(prop)
	except Exception:
		if "Kamra Agent" not in frappe.get_roles() and \
		   frappe.session.user != "Administrator":
			raise
	return {"invoice_number": _close_folio(folio, prop)}


def _close_folio(folio: str, prop: str | None) -> str:
	"""close_folio once it may: closed, and on the record."""
	from kamra.folio import close_folio as _close
	was_open = frappe.db.get_value("Folio", folio, "status") != "Closed"
	invoice_number = _close(folio)
	if was_open:
		from kamra.savings import log_action
		log_action("close_folio", "Folio", folio, prop,
		           rationale=f"Folio closed, invoice {invoice_number}")
	return invoice_number


@frappe.whitelist(methods=["POST"])
@require_perm("Folio", "bill")
@retry_lost_race(turn=folio_property)
def post_allowance(folio: str, amount: float, reason: str = "",
                   gst_rate: float = 0, pin: str | None = None,
                   reason_code: str | None = None):
	"""Write off part of a bill against a specific folio, with a reason.

	When the property wants a manager's approval (Settings, Finance:
	allowance_approval / allowance_approval_above) or the reason code needs
	a supervisor, the allowance does not touch the folio yet: it becomes a
	Pending Allowance Request ({"pending": True, "request": ...}) that a
	manager approves on the spot with their PIN, or later from the list
	(decide_allowance). A manager's own allowance posts at once, signed
	with their own PIN (`pin`) whatever the property's cashier PIN setting.
	AI agents can ask, never approve. Every allowance that posts gets a
	voucher serial (allowance_voucher)."""
	from kamra.localization import money_text
	_pin_guard(folio, pin)
	doc = frappe.get_doc("Folio", folio)
	if doc.status == "Closed":
		frappe.throw(_("This folio is settled - pass the allowance on the "
		               "guest's open folio, or cancel the invoice first."))
	amount = round(abs(flt(amount)), 2)
	if not amount:
		frappe.throw(_("Allowance amount is required."))
	text = _allowance_reason(reason_code, reason)
	_check_allowance_tax(doc.name, gst_rate)
	if _allowance_needs_approval(doc.property, amount, reason_code):
		from kamra.credit import _is_agent
		if _is_agent() or not _may_approve_allowance(doc.property):
			req = frappe.get_doc({
				"doctype": "Allowance Request", "property": doc.property,
				"folio": doc.name, "reservation": doc.reservation,
				"amount": amount, "gst_rate": flt(gst_rate),
				"reason_code": reason_code or None, "reason": text,
				"status": "Pending", "requested_by": frappe.session.user,
				"requested_on": now_datetime(),
				"channel": agent_channel() or "Desk",
			}).insert(ignore_permissions=True)
			from kamra.webhooks import emit_approval
			emit_approval("approval.requested", req)
			from kamra.savings import log_action
			log_action("allowance_requested", "Folio", doc.name, doc.property,
			           rationale=f"Asked for an allowance of "
			                     f"{money_text(doc.property, amount)}: {text}",
			           channel=agent_channel() or "Desk",
			           approval_status="Pending")
			return {"ok": True, "pending": True, "request": req.name,
			        "folio": folio}
		# a manager's own allowance: they are the approval, and sign it
		# with their PIN like the paper voucher
		from kamra.authz import verify_supervisor
		approver = verify_supervisor(doc.property, frappe.session.user, pin)
		serial = _post_allowance(doc.name, amount, text, gst_rate, approver,
		                         reason_code=reason_code)
		return {"ok": True, "folio": folio, "approved_by": approver,
		        "serial": serial}
	serial = _post_allowance(doc.name, amount, text, gst_rate,
	                         reason_code=reason_code)
	return {"ok": True, "folio": folio, "serial": serial}


def _discount_lines(doc, kind: str, value: float, basis: str) -> list[dict]:
	"""What a discount takes off the room nights on the bill, one line per
	tax rate (the allowance reverses tax at the rate of the nights it
	reduces). Percent is the same per night or for the stay; an Amount is
	either for the stay (spread over the rates by value) or per room night."""
	groups: dict[float, dict] = {}
	from kamra.folio import voided_rows
	voided = voided_rows(doc)
	for c in doc.charges:
		if c.charge_type != "Room" or flt(c.amount) <= 0 or c.name in voided:
			continue
		g = groups.setdefault(flt(c.gst_rate), {"base": 0.0, "nights": 0})
		g["base"] += flt(c.amount)
		g["nights"] += 1
	if not groups:
		frappe.throw(_("There are no room nights on this bill yet. A discount "
		               "comes off posted nights: give it after night audit or "
		               "at check-out."))
	base = sum(g["base"] for g in groups.values())
	value = flt(value)
	if value <= 0:
		frappe.throw(_("Enter a discount above zero."))
	if kind == "Percent":
		if value > 100:
			frappe.throw(_("A discount can't be more than 100%."))
		want = {r: g["base"] * value / 100 for r, g in groups.items()}
	elif basis == "Night":
		want = {r: value * g["nights"] for r, g in groups.items()}
	else:
		want = {r: value * g["base"] / base for r, g in groups.items()}
	lines = [{"gst_rate": r, "amount": round(a, 2), "nights": groups[r]["nights"],
	          "base": round(groups[r]["base"], 2)} for r, a in want.items() if round(a, 2) > 0]
	if sum(ln["amount"] for ln in lines) > base + 0.005:
		from kamra.localization import money_text
		frappe.throw(_("The discount is more than the room nights on the bill ({0}).")
		             .format(money_text(doc.property, base)))
	return lines


def _discount_tax_inclusive(lines: list[dict]) -> float:
	"""How much an allowance set of lines takes off the folio balance
	(base + the tax those lines reverse)."""
	return round(sum(flt(ln["amount"]) * (1 + flt(ln["gst_rate"]) / 100)
	                 for ln in lines), 2)


def _asked_at_check_out(doc) -> float:
	"""What the check-out sheet asks the guest for on this bill: of a room in house on its own, and of the room its
	group's bill is settled with. Not what the platform's virtual card has yet to pay."""
	from kamra.checkout import checkout_context as _context
	from kamra.group_money import settled_with
	if doc.folio_type == "Group":
		stay = next((r.name for r in frappe.get_all(
			"Reservation", filters={"group_booking": doc.group_booking, "status": "Checked In"},
			fields=["name", "group_booking"]) if settled_with(r)), None) if doc.group_booking else None
	else:
		stay = frappe.db.get_value("Reservation", {"name": doc.reservation or "", "status": "Checked In"}, "name")
	if not stay:
		return 0.0
	sheet = _context(stay)
	asked = sum(flt(c["amount"]) for c in sheet["collect"] if c["folio"] == doc.name and not c["invoiced"])
	return round(asked - flt((sheet["virtual_card"] or {}).get("amount")), 2)


def _cap_discount_to_open_balance(doc, lines: list[dict]) -> list[dict]:
	"""Refuse a discount on a settled open folio, and never let one push
	the balance below zero. The room-night base cap in `_discount_lines`
	still applies first; this is a second guard against the open balance
	(tax-inclusive), so a fully paid folio cannot take a discount. In house,
	what is open is what check-out asks for, with the nights it has yet to
	post: the sheet offers the discount next to that figure."""
	balance = flt(doc.balance)
	impact = _discount_tax_inclusive(lines)
	if impact > balance + 0.005:
		balance = max(balance, _asked_at_check_out(doc))
	if balance <= 0:
		frappe.throw(_("This folio has no open balance. Use a refund or "
		               "credit note instead."))
	if impact <= balance + 0.005:
		return lines
	# Scale each line's pre-tax amount so the tax-inclusive total fits.
	# Lines share one scale so the mix of GST rates stays proportional.
	scale = balance / impact if impact else 0
	capped = []
	for ln in lines:
		amount = round(flt(ln["amount"]) * scale, 2)
		if amount > 0:
			capped.append({**ln, "amount": amount})
	if not capped or _discount_tax_inclusive(capped) <= 0:
		frappe.throw(_("This folio has no open balance. Use a refund or "
		               "credit note instead."))
	# Fix residual rounding so we never exceed the open balance.
	while capped and _discount_tax_inclusive(capped) > balance + 0.005:
		capped[-1]["amount"] = round(flt(capped[-1]["amount"]) - 0.01, 2)
		if capped[-1]["amount"] <= 0:
			capped.pop()
	if not capped:
		frappe.throw(_("This folio has no open balance. Use a refund or "
		               "credit note instead."))
	return capped


@frappe.whitelist(methods=["POST"])
@require_roles("Finance", "Front Desk", "Kamra Agent")
@retry_lost_race(turn=folio_property)
def post_discount(folio: str, value: float = 0, kind: str = "Percent",
                  basis: str = "Stay", reason: str = "",
                  reason_code: str | None = None, pin: str | None = None,
                  voucher_code: str | None = None, preview: int = 0):
	"""Give a discount on the room nights already on the bill: a percent, or
	an amount for the whole stay or per room night. A promo code
	(voucher_code, a Discount Voucher) sets the kind and value instead.

	It posts as an allowance, so the property's allowance approval, the
	voucher serial and the allowance report all apply: above the approval
	line the desk only asks and a manager approves. preview=1 returns the
	lines without posting."""
	from kamra.localization import money_text
	doc = frappe.get_doc("Folio", folio)
	if doc.status == "Closed":
		frappe.throw(_("This folio is settled - give the discount on the guest's "
		               "open folio, or cancel the invoice first."))
	if kind not in ("Percent", "Amount") or basis not in ("Stay", "Night"):
		frappe.throw(_("Pick a percent or an amount, per night or for the stay."))
	label = ""
	if (voucher_code or "").strip():
		from kamra.folio import voided_rows
		from kamra.pricing import validate_voucher
		voided = voided_rows(doc)
		nights = sum(1 for c in doc.charges if c.charge_type == "Room"
		             and not c.get("reversal_of") and c.name not in voided)
		v = validate_voucher(doc.property, voucher_code, max(nights, 1))
		if any(v.voucher_code in (c.description or "") for c in doc.charges
		       if c.charge_type == "Allowance") or (
			doc.reservation and frappe.db.get_value(
				"Reservation", doc.reservation, "voucher") == v.name):
			frappe.throw(_("Promo code {0} is already on this stay.").format(v.voucher_code))
		kind = "Percent" if v.discount_type == "Percent" else "Amount"
		value, basis = flt(v.value), "Stay"
		label = _("Promo code {0}", lang=kept_lang()).format(v.voucher_code)
	lines = _cap_discount_to_open_balance(doc, _discount_lines(doc, kind, value, basis))
	total = sum(ln["amount"] for ln in lines)
	if not label:
		with kept_language():
			label = (_("Discount {0}%").format(f"{flt(value):g}") if kind == "Percent"
			         else _("Discount {0} per night").format(money_text(doc.property, value, short=True))
			         if basis == "Night" else _("Discount"))
	if cint(preview):
		return {"lines": lines, "total": round(total, 2), "label": label}
	note = (reason or "").strip()
	if not (note or reason_code or (voucher_code or "").strip()):
		frappe.throw(_("A discount needs a reason - it goes on the record."))
	# post_allowance puts the reason code's text in front of this
	text = f"{label}: {note}" if note else label
	results = [post_allowance(folio, ln["amount"], reason=text,
	                          gst_rate=ln["gst_rate"], pin=pin,
	                          reason_code=reason_code)
	           for ln in lines]
	if (voucher_code or "").strip():
		from kamra.pricing import consume_voucher_use
		consume_voucher_use(v.name)
	return {"ok": True, "folio": folio, "total": round(total, 2),
	        "pending": any(r.get("pending") for r in results), "results": results}


_ALLOWANCE_APPROVERS = {
	"Hotel Admin": ("Hotel Admin",),
	"Hotel Admin or Finance": ("Hotel Admin", "Finance"),
}


def _allowance_approver_roles(prop: str) -> tuple:
	"""Roles that approve an allowance here. With the setting Off, only a
	supervisor reason code asks, and the usual supervisor roles decide."""
	from kamra.settings import get_setting
	return _ALLOWANCE_APPROVERS.get(get_setting(prop, "allowance_approval"),
	                                ("Hotel Admin", "Finance"))


def _may_approve_allowance(prop: str, user: str | None = None) -> bool:
	user = user or frappe.session.user
	return user == "Administrator" or bool(
		set(_allowance_approver_roles(prop) + ("System Manager",))
		& set(frappe.get_roles(user)))


def _check_allowance_tax(folio: str, gst_rate) -> None:
	"""An allowance reverses tax at a rate the bill can carry: one of the
	country pack's rates, or a rate already on this folio's charges. A
	made-up rate would write off far more than the approval check saw."""
	from kamra.localization import pack_for
	prop = frappe.db.get_value("Folio", folio, "property")
	allowed = {0.0} | {flt(r) for r in pack_for(prop).tax_rate_options(prop)}
	allowed |= {flt(r) for r in frappe.get_all(
		"Folio Charge", filters={"parent": folio, "parenttype": "Folio",
		                         "amount": (">", 0)},
		pluck="gst_rate", distinct=True)}
	if flt(gst_rate) not in allowed:
		frappe.throw(_("Tax rate {0}% is not allowed. Use one of: {1}.").format(
			f"{flt(gst_rate):g}", ", ".join(f"{r:g}" for r in sorted(allowed))))


def _allowance_needs_approval(prop: str, amount: float,
                              reason_code: str | None) -> bool:
	from kamra.settings import get_setting
	if reason_code and frappe.db.get_value("Reason Code", reason_code,
	                                       "requires_supervisor"):
		return True
	if get_setting(prop, "allowance_approval") not in _ALLOWANCE_APPROVERS:
		return False
	return amount > flt(get_setting(prop, "allowance_approval_above"))


def _allowance_reason(reason_code: str | None, reason: str) -> str:
	"""The text that goes on the bill and the record: the reason code's
	description (an Adjust code), then the desk's note."""
	note = (reason or "").strip()
	if reason_code:
		from kamra.ledger import ensure_default_reason_codes
		ensure_default_reason_codes()
		row = frappe.db.get_value("Reason Code", reason_code,
		                          ["category", "description", "disabled"],
		                          as_dict=True)
		if not row or row.disabled:
			frappe.throw(_("That reason code is not in use."))
		if row.category != "Adjust":
			frappe.throw(_("Pick an Adjust reason code for an allowance."))
		# the bill says it in its own language, as the desk's list does
		said = _(row.description, lang=kept_lang())
		return f"{said}: {note}" if note else said
	if not note:
		frappe.throw(_("An allowance needs a reason - it goes on the record."))
	return note


def _allowance_serial(prop: str) -> str:
	"""The next voucher number: ALW-<property short code>-<YY>-#####, one
	series per short code, taken only when an allowance posts. A changed
	short code starts a new series; the old one is never reused."""
	from frappe.model.naming import make_autoname
	from kamra.kamra.doctype.property.property import default_short_code
	code = (frappe.db.get_value("Property", prop, "short_code")
	        or default_short_code(prop, exclude=prop))
	return make_autoname(f"ALW-{code}-.YY.-.#####")


def _post_allowance(folio: str, amount: float, text: str, gst_rate,
                    approver: str | None = None,
                    requested_by: str | None = None, req=None,
                    reason_code: str | None = None) -> str:
	"""The one allowance writer behind the desk, approvals and agents.
	Every allowance that posts gets a voucher serial, kept on the bill line
	and on its Allowance Request: the approved request (`req`, the caller
	saves it), or an Approved one written here for an allowance that
	posted straight away. Returns the serial."""
	_check_allowance_tax(folio, gst_rate)  # also guards approval of an older request
	prop = frappe.db.get_value("Folio", folio, "property")
	serial = _allowance_serial(prop)
	from kamra.folio import post_allowance as _allow
	_allow(folio, amount, text, flt(gst_rate), approver=approver,
	       requested_by=requested_by, serial=serial)
	from kamra.group_money import settle_folio
	settle_folio(folio)
	if req is None:
		now = now_datetime()
		req = frappe.get_doc({
			"doctype": "Allowance Request", "property": prop, "folio": folio,
			"reservation": frappe.db.get_value("Folio", folio, "reservation"),
			"amount": amount, "gst_rate": flt(gst_rate),
			"reason_code": reason_code or None, "reason": text,
			"status": "Approved", "requested_by": frappe.session.user,
			"requested_on": now, "channel": agent_channel() or "Desk",
			"decided_by": approver, "decided_on": now if approver else None,
			"serial": serial})
		req.flags.kamra_decision = True
		req.insert(ignore_permissions=True)
	else:
		req.serial = serial
	from kamra.webhooks import emit_discount_applied
	emit_discount_applied(folio, amount, gst_rate, text, serial, approver, req.name)
	from kamra.savings import log_action
	from kamra.localization import money_text
	log_action("allowance", "Folio", folio,
	           rationale=f"Allowance {serial} {money_text(prop, amount)}: {text}",
	           approver=approver)
	return serial


@frappe.whitelist(methods=["POST"])
@require_perm("Folio", "handle_allowances")
@retry_lost_race(turn=property_of("Allowance Request", "allowance_request"))
def decide_allowance(allowance_request: str, approve: int = 1,
                     note: str = "", pin: str | None = None,
                     supervisor: str | None = None,
                     supervisor_pin: str | None = None):
	"""Approve or reject a pending allowance. The approver is the signed-in
	manager, or, on the spot at the desk, a manager who picks their name
	and types their own PIN (supervisor + supervisor_pin). Approving posts
	it on the folio; a rejection needs a note and is kept with who and why.
	AI agents never decide."""
	from kamra.credit import _is_agent
	from kamra.localization import money_text
	if _is_agent():
		frappe.throw(_("An AI agent can't approve or reject an allowance. "
		               "Ask a manager."), frappe.PermissionError)
	req = frappe.get_doc("Allowance Request", allowance_request, for_update=True)
	if req.status != "Pending":
		frappe.throw(_("This allowance was already {0}.").format(
			_(req.status, context="allowance status").lower()))
	approver = (supervisor or "").strip() or frappe.session.user
	if cint(approve) and approver == req.requested_by:
		frappe.throw(_("You asked for this allowance; another manager approves it."),
		             frappe.PermissionError)
	if not _may_approve_allowance(req.property, approver):
		frappe.throw(_("{0} can't approve allowances here. It needs: {1}.").format(
			approver, ", ".join(_(r) for r in _allowance_approver_roles(req.property))),
			frappe.PermissionError)
	if supervisor or cint(approve):
		# an approval is signed with the manager's own PIN every time, even
		# when they are the one signed in and the property's cashier PIN is off
		from kamra.authz import verify_supervisor
		verify_supervisor(req.property, approver,
		                  supervisor_pin if supervisor else (pin or supervisor_pin))
	else:
		_pin_guard(req.folio, pin)
	note = (note or "").strip()
	if cint(approve) and req.get("kind") == "Write Off":
		# a bad-debt write-off on a company's account (#522): the bill is
		# settled by design, so no open-folio check; post_write_off rechecks
		# what the bill owes now
		from kamra.receivables import post_write_off
		post_write_off(req.city_ledger_account, req.folio, flt(req.amount),
		               req.reason, approver)
		req.status = "Approved"
	elif cint(approve):
		if frappe.db.get_value("Folio", req.folio, "status") == "Closed":
			frappe.throw(_("This folio is settled now. Reject this request and "
			               "pass the allowance on the guest's open folio."))
		_post_allowance(req.folio, flt(req.amount), req.reason, req.gst_rate,
		                approver, requested_by=req.requested_by, req=req)
		req.status = "Approved"
	else:
		if not note:
			frappe.throw(_("Say why the allowance is rejected - it goes on the record."))
		req.status = "Rejected"
		from kamra.savings import log_action
		log_action("allowance_rejected", "Folio", req.folio, req.property,
		           rationale=f"Rejected {money_text(req.property, req.amount)} "
		                     f"({req.reason}) asked by {req.requested_by}: {note}",
		           approver=approver, approval_status="Rejected")
	req.decided_by = approver
	req.decided_on = now_datetime()
	req.decision_note = note
	req.flags.kamra_decision = True
	req.save(ignore_permissions=True)
	from kamra.webhooks import emit_approval
	emit_approval("approval.decided", req)
	return {"ok": True, "request": req.name, "status": req.status,
	        "decided_by": approver, "serial": req.serial}


@frappe.whitelist()
@require_perm("Folio", "bill")
def allowance_requests(property: str, status: str = "Pending",
                       folio: str | None = None,
                       city_ledger_account: str | None = None):
	"""Allowances waiting for a manager (or decided ones, by status), with
	the stay they are for. can_decide says if the caller may approve."""
	assert_property_access(property)
	filters = {"property": property}
	if status:
		filters["status"] = status
	if folio:
		filters["folio"] = folio
	if city_ledger_account:
		filters["city_ledger_account"] = city_ledger_account
	rows = frappe.get_all(
		"Allowance Request", filters=filters,
		fields=["name", "serial", "kind", "city_ledger_account", "folio",
		        "reservation", "amount", "gst_rate",
		        "reason_code", "reason", "status", "requested_by",
		        "requested_on", "channel", "decided_by", "decided_on",
		        "decision_note"],
		order_by="requested_on desc", limit_page_length=200)
	stays = {r.name: r for r in frappe.get_all(
		"Reservation",
		filters={"name": ["in", list({r.reservation for r in rows if r.reservation}) or [""]]},
		fields=["name", "guest_name", "room"])}
	folios = {f.name: f for f in frappe.get_all(
		"Folio", filters={"name": ["in", list({r.folio for r in rows}) or [""]]},
		fields=["name", "status", "bill_to_name"])}
	people = {u.name: u for u in frappe.get_all(
		"User", filters={"name": ["in", list({r.decided_by for r in rows if r.decided_by}) or [""]]},
		fields=["name", "full_name", "kamra_job_title"])}
	for r in rows:
		s = stays.get(r.reservation) or {}
		f = folios.get(r.folio) or {}
		u = people.get(r.decided_by) or {}
		r.update(guest_name=s.get("guest_name"), room=s.get("room"),
		         folio_status=f.get("status"),
		         bill_to_name=f.get("bill_to_name"),
		         decided_by_name=u.get("full_name"),
		         decided_by_title=u.get("kamra_job_title"))
	from kamra.credit import _is_agent
	return {"requests": rows,
	        "can_decide": not _is_agent() and _may_approve_allowance(property)}


@frappe.whitelist()
@require_perm("Folio", "handle_allowances")
def allowance_voucher(allowance_request: str):
	"""The printable allowance voucher for a posted allowance, by request
	name or serial: who asked, the manager who approved it with their PIN,
	and what it took off the bill. Rejected or waiting requests have none."""
	name = frappe.db.get_value("Allowance Request",
	                           {"serial": allowance_request}) or allowance_request
	if not frappe.db.exists("Allowance Request", name):
		frappe.throw(_("No such allowance."), frappe.DoesNotExistError)
	req = frappe.get_doc("Allowance Request", name)
	assert_property_access(req.property)
	if req.status != "Approved" or not req.serial:
		frappe.throw(_("Only a posted allowance has a voucher."))
	prop = frappe.get_doc("Property", req.property)
	stay = frappe.db.get_value("Reservation", req.reservation,
	                           ["guest_name", "room"], as_dict=True) or {}
	line = frappe.db.get_value(
		"Folio Charge", {"parent": req.folio, "allowance_serial": req.serial},
		["amount", "gst_amount", "total"], as_dict=True) or {}
	from frappe.utils import get_fullname

	from kamra.guest_contact import _language
	from kamra.localization import invoice_language
	approver_roles = frappe.get_roles(req.decided_by) if req.decided_by else []
	role = next((r for r in _allowance_approver_roles(req.property)
	             + ("System Manager",) if r in approver_roles), None)
	title = (frappe.db.get_value("User", req.decided_by, "kamra_job_title")
	         if req.decided_by else None)
	return {
		"property": {
			"property_name": prop.property_name,
			"address": ", ".join(p for p in (prop.address_line, prop.city,
			                                 prop.state, prop.pincode) if p),
			"phone": prop.phone,
		},
		"language": _language(frappe.get_doc("Reservation", req.reservation) if req.reservation else None,
		                      invoice_language(prop)),
		"name": req.name, "serial": req.serial,
		"posted_on": str(req.decided_on or req.modified),
		"folio": req.folio,
		"bill_to_name": frappe.db.get_value("Folio", req.folio, "bill_to_name"),
		"reservation": req.reservation,
		"guest_name": stay.get("guest_name"),
		"room": frappe.db.get_value("Room", stay.get("room"), "room_number")
		if stay.get("room") else None,
		"amount": flt(req.amount), "gst_rate": flt(req.gst_rate),
		"tax": abs(flt(line.get("gst_amount"))),
		"total": abs(flt(line.get("total"))) or flt(req.amount),
		"reason_code": req.reason_code, "reason": req.reason,
		"requested_by": req.requested_by,
		"requested_by_name": get_fullname(req.requested_by),
		"requested_on": str(req.requested_on or ""),
		"channel": req.channel,
		"approved_by": req.decided_by,
		"approved_by_name": get_fullname(req.decided_by) if req.decided_by else None,
		"approved_by_role": role,
		# the staff job title from Staff & access, or the role when unset
		"approved_by_title": title or role,
		# every approval since vouchers began is signed with the PIN
		"approved_with_pin": bool(req.decided_by),
		"approved_on": str(req.decided_on or ""),
	}


@frappe.whitelist()
@require_perm("Folio", "handle_allowances")
def allowance_approvers(property: str):
	"""Managers who can approve an allowance on the spot here (role from
	the property setting, cashier PIN set). Names only."""
	assert_property_access(property)
	from kamra.authz import supervisors_for
	return supervisors_for(property, roles=_allowance_approver_roles(property))


@frappe.whitelist(methods=["POST"])
@require_perm("Folio", "bill")
@retry_lost_race(turn=folio_property)
def part_settle_folio(folio: str, pin: str | None = None):
	"""Interim invoice mid-stay: freeze the paid folio, open a fresh one."""
	_pin_guard(folio, pin)
	from kamra.folio import part_settle as _settle
	return _settle(folio)


@frappe.whitelist(methods=["POST"])
@require_perm("Folio", "bill")
@retry_lost_race(turn=folio_property)
def cancel_invoice(folio: str, reason: str, pin: str | None = None):
	"""Void an invoice into the register and reopen the folio for correction."""
	_pin_guard(folio, pin)
	from kamra.folio import cancel_invoice as _cancel
	out = _cancel(folio, reason)
	from kamra.savings import log_action
	log_action("cancel_invoice", "Folio", folio,
	           rationale=f"Invoice {out['cancelled']} cancelled: {reason}")
	return out


@frappe.whitelist()
@require_perm("Folio", "bill")
@reads_only
def folio_invoice(folio: str):
	"""Everything the bill needs to print itself.

	A tax invoice is a legal document, not a screenshot of a table: the
	service code belongs on each LINE (a room night, a restaurant cover
	and a laundry bag are three different supplies), the tax has to be
	named the way the country names it, the total has to appear in words,
	and the guest wants a summary by what they bought before they read
	forty lines. All of that is assembled here so every surface that
	prints a bill - the folio screen, a PDF, an email - agrees.

	Statement fields (stable for integrations):

	- `lines`: each charge line: row, posting_date, stay_date,
	  charge_type, description, qty, rate, amount (pre-tax), gst_rate,
	  gst_amount, total, service_code, transaction_code, gl_code (as
	  posted), corrects_row (a correction's original line), reservation,
	  is_alcohol, auto_posted
	- `payments`: row, posting_date, payment_kind, mode, amount (refunds
	  negative), reference, currency, fx_amount, exchange_rate,
	  transaction_code, gl_code, refund_of (the payment a refund is against)
	- `statement`: lines and payments in date order: date, row, kind
	  (Charge or the payment kind), charge_type, description, reference,
	  method, transaction_code, gl_code, charges, credits, tax, balance
	  (running)
	- `tax_summary`: per rate, taxable, total_tax and the country's parts
	- `allocations`: company payments that cleared this bill: payment,
	  account, posting_date, reference, amount
	- `folio`, `bill_to`, `guest`, `stay`, `property`, `document`
	- `language`: the one it is printed in: the booking's, else the bills'.
	  `document` has its title, amount in words and footer in it;
	  `document.screen`, the same three in the panel's, when a panel asks
	"""
	from kamra import localization as loc
	from kamra.channel_payments import (
		VIRTUAL_CARD, _guest_payments, back_now, card_due, card_paid_over, is_virtual_card_payment, paid_by_the_guest)
	from kamra.checkout import _refund_sources
	from kamra.folio import shown_line_totals
	from kamra.guest_contact import _language

	doc = frappe.get_doc("Folio", folio)
	prop = frappe.get_doc("Property", doc.property)
	# an Account folio (raised on a company's AR account) has no stay
	res = frappe.get_doc("Reservation", doc.reservation) if doc.reservation else None
	pack = loc.pack_for(doc.property)
	_loc_ctx = pack.invoice_context(prop)
	language = _language(res, loc.invoice_language(prop))

	# B2B: corporate bookings carry the buyer's GSTIN on the invoice.
	# A group master folio bills to the GROUP's company.
	bill_to = None
	# a guest's own bill in a shared room is made out to that guest, never
	# the company
	bill_company = None if doc.get("bill_to_name") or not res else res.company
	if doc.folio_type == "Group" and doc.get("group_booking"):
		bill_company = frappe.db.get_value(
			"Group Booking", doc.group_booking, "company") or bill_company
	if doc.folio_type == "Account":
		# billed to the account it was raised on (as zatca._folio_buyer)
		account = frappe.db.get_value(
			"City Ledger Entry", {"folio": doc.name, "kind": "Invoice"},
			"account", order_by="creation asc")
		bill_company = account and frappe.db.get_value(
			"City Ledger Account", account, "company")
	if bill_company:
		company = frappe.db.get_value(
			"Corporate Account", bill_company, ["company_name", "gstin"], as_dict=True)
		if company:
			bill_to = {"name": company.company_name, "gstin": company.gstin}

	if doc.get("bill_to_name"):
		bill_to = {"name": doc.bill_to_name, "gstin": None}
	buyer_tax_id = (bill_to or {}).get("gstin")
	split = loc.tax_split(pack, prop, buyer_tax_id)

	# per-line service codes + a summary of what was actually bought
	lines, by_rate, by_head = [], {}, {}
	for c in doc.charges:
		code = loc.service_code_for(pack, prop, c.charge_type)
		lines.append({
			"row": c.name, "posting_date": str(c.posting_date),
			"charge_type": c.charge_type, "description": c.description,
			"qty": c.qty, "rate": c.rate, "amount": c.amount,
			"gst_rate": c.gst_rate, "gst_amount": c.gst_amount,
			"total": c.total, "is_alcohol": c.is_alcohol,
			"auto_posted": c.auto_posted,
			"service_code": (code or {}).get("value"),
			"transaction_code": c.get("transaction_code"),
			"gl_code": c.get("gl_code"),
			"corrects_row": c.get("corrects_row"),
			"reservation": c.get("reservation"),
			"stay_date": str(c.stay_date) if c.get("stay_date") else None,
		})
		key = float(c.gst_rate or 0)
		slot = by_rate.setdefault(key, {"taxable": 0.0, "tax": 0.0})
		slot["taxable"] += float(c.amount or 0)
		slot["tax"] += float(c.gst_amount or 0)
		# the guest's bill calls an allowance what it is to them: a discount
		head_name = "Discount" if c.charge_type == "Allowance" else (c.charge_type or "Other")
		head = by_head.setdefault(
			head_name,
			{"head": head_name, "amount": 0.0, "tax": 0.0,
			 "total": 0.0, "lines": 0, "service_code": (code or {}).get("value")})
		head["amount"] += float(c.amount or 0)
		head["tax"] += float(c.gst_amount or 0)
		head["total"] += float(c.total or 0)
		head["lines"] += 1

	settled = bool(doc.invoice_number)
	# what the tax authority requires ON the bill (ZATCA: QR + Arabic title)
	statutory = loc.invoice_print_block(
		pack, "Folio", doc.name, doc.invoice_number) if settled else None
	payments = [{
		"row": p.name, "posting_date": str(p.posting_date),
		"payment_kind": p.payment_kind, "mode": p.mode,
		"amount": p.amount, "reference": p.reference,
		"currency": p.currency, "fx_amount": p.get("fx_amount"),
		"exchange_rate": p.get("exchange_rate"),
		"transaction_code": p.get("transaction_code"),
		"gl_code": p.get("gl_code"), "refund_of": p.get("refund_of"),
	} for p in doc.payments]
	over = card_paid_over(res, _guest_payments(res)) if res and doc.folio_type == "Guest" else 0.0
	# of a stay the platform's virtual card pays, the guest's payments, the ones the check-out sheet gives back
	theirs = None
	if res and doc.folio_type == "Guest" and res.get("ota_collect") == VIRTUAL_CARD:
		theirs = {row for row, _left, _mode in _refund_sources(res, doc, paid_by_the_guest(res, doc.payments))[0]}

	def worded(lang: str) -> dict:
		return {
			# a bill before settlement is provisional and must say so - the
			# invoice number only exists once the folio closes
			"title": (statutory or {}).get("title") or (
				_(loc.invoice_title(pack), lang=lang) if settled else _("Provisional Bill", lang=lang)),
			"amount_in_words": loc.amount_in_words(
				pack, prop, doc.grand_total, lang.replace("_", "-").split("-")[0].lower()),
			"footer": _(_loc_ctx["footer"], lang=lang) if _loc_ctx.get("footer") else None,
		}

	return {
		"language": language,
		"folio": doc.as_dict(),
		"lines": lines,
		# {row: what the line says on the bill}: its lines add up to grand_total (folio.shown_line_totals)
		"shown_totals": shown_line_totals(doc),
		"payments": payments,
		"at_checkout": _bill_at_checkout(doc),
		"refundable": [{"row": p.name, "reference": p.reference, "mode": p.mode, "posting_date": str(p.posting_date), "left": left,
		                # the virtual card's: what is over on it goes back, whatever the guest owes
		                **({"over": min(left, over)} if over and is_virtual_card_payment(p) else {}),
		                # and one that is not the guest's is never proposed: given back there, the guest was asked for it again
		                **({"card": True} if theirs is not None and p.name not in theirs else {}),
		                # paid in another currency: it goes back in it, at its own rate
		                "currency": p.currency if flt(p.get("fx_amount")) else None, "rate": flt(p.get("exchange_rate")) or None}
		               for p in doc.payments
		               if p.payment_kind in ("Payment", "Advance") and float(p.amount or 0) > 0
		               and p.mode not in ("OTA Prepaid", "Company Credit")
		               and not (p.reference or "").startswith("Advance to ")  # folio.ADVANCE_TO
		               and (left := _left_of_payment(doc, p)) > 0.005] if doc.status != "Closed" or _card_left_on_bill(doc) else [],
		"statement": _folio_statement(lines, payments),
		"allocations": _folio_allocations(doc.name),
		"bill_to": bill_to,
		"statutory": statutory,
		# the tax receipt someone else issues (Uruguay's CFE), open or settled -
		# the desk's card, not the printed block above
		"fiscal_documents": loc.folio_fiscal_documents(pack, doc.name),
		"document": {
			**worded(language),
			**({"screen": worded(frappe.local.lang)} if kept_lang() else {}),
			"title_local": (statutory or {}).get("title_ar"),
			"is_final": settled,
			"number": doc.invoice_number or doc.name,
			"date": str(doc.closed_on or "")[:10] or nowdate(),
			# the hotel's own lines under the statutory one - CIN, bank
			# details for a transfer
			"invoice_footer": prop.get("invoice_footer"),
			# None when the pack has no service code: no borrowed GST column
			"service_code_label": (_loc_ctx.get("service_code") or {}).get("label"),
		},
		"property": {
			"name": prop.property_name, "legal_name": prop.legal_name,
			"logo_url": prop.get("logo_url"),
			"address_line": prop.address_line, "city": prop.city,
			"state": prop.state, "pincode": prop.pincode,
			"address": ", ".join(filter(None, [prop.address_line, prop.city,  # nosemgrep: frappe-no-functional-code -- filter(None, ...) drops empty address parts; equivalent to a comprehension
			                                   prop.state, prop.pincode])),
			"gstin": prop.gstin, "phone": prop.phone, "email": prop.email,
			"website": prop.get("website"),
			# country pack owns the service code + place-of-supply rule
			"sac": _loc_ctx["sac"],
			"place_of_supply": _loc_ctx["place_of_supply"],
			"tax_label": _loc_ctx["tax_label"],
			"tax_id_label": _loc_ctx["tax_id_label"],
			"tax_note": loc.invoice_tax_note(pack),
		},
		"guest": _invoice_guest(res) if res else {"name": doc.guest_name},
		"stay": {"reservation": None, "company": bill_company} if not res else {
			"reservation": res.name, "status": res.status,
			"check_in": str(res.check_in_date),
			"check_out": str(res.check_out_date),
			"arrival": str(res.get("actual_check_in") or "") or None,
			"departure": str(res.get("actual_check_out") or "") or None,
			"nights": res.nights, "room": res.room,
			"room_type": res.room_type,
			"adults": res.adults, "children": res.children,
			"pax": int(res.adults or 0) + int(res.children or 0),
			"meal_plan": res.get("meal_plan"),
			"company": res.company,
			"group_booking": res.get("group_booking"),
			"booked_by_name": res.get("booked_by_name"),
			"booked_by_phone": res.get("booked_by_phone"),
			"contact_preference": res.get("contact_preference"),
			# the platform's virtual card pays this stay: a payment on its bill may be charged to that card
			# (none once it was charged all of its part: what is left is the guest's)
			"virtual_card": (res.get("channel") or "OTA") if doc.folio_type == "Guest"
			and res.get("ota_collect") == "Virtual card" and card_due(res.name) else None,
			# what may be charged to it now: the amount a payment opens with, marked as the card's
			"virtual_card_due": _card_left(res, doc) if doc.folio_type == "Guest" else 0.0,
			# the guest left with it to charge: it is, though the bill is invoiced (94A)
			"card_left": _card_left_on_bill(doc),
			# and what is left for the guest to pay without it, on the stay's own bill
			"guest_due": _guest_left(res, doc) if doc.folio_type == "Guest" else None,
			# what goes back to the guest though the bill owes the card's part, which did not go through
			"refund_now": back_now(res.name) if doc.folio_type == "Guest" else 0.0,
		},
		"summary_by_head": sorted(by_head.values(), key=lambda h: -h["total"]),
		"tax_summary": [
			{"rate": rate, "taxable": v["taxable"], "total_tax": v["tax"],
			 "parts": [{"label": label.upper(),
			            "rate": round(rate * float(share), 4),
			            "amount": v["tax"] * float(share)}
			           for label, share in split]}
			for rate, v in sorted(by_rate.items())
		],
		# kept for callers written against the pre-v2 shape
		"gst_summary": [
			{"rate": rate, "taxable": v["taxable"],
			 "cgst": v["tax"] * float(split[0][1]),
			 "sgst": v["tax"] * float(split[-1][1]),
			 "total_tax": v["tax"]}
			for rate, v in sorted(by_rate.items())
		],
	}


def _card_left_on_bill(folio) -> bool:
	"""Whether the bill is of a stay that left with the platform's virtual card to charge (channel_payments.left_uncharged):
	the card's payment, and what goes back to the guest after, are written on it though it is invoiced."""
	from kamra.channel_payments import left_uncharged
	return bool(folio.reservation and (folio.folio_type or "Guest") == "Guest"
	            and left_uncharged(frappe.get_doc("Reservation", folio.reservation)))


def _card_left(res, folio) -> float:
	"""What to charge the platform's virtual card for this bill now
	(channel_payments.card_due_today): never more than what the bill of a stay
	that ended still owes, unless a payment of it was the guest's own card
	(channel_payments.card_first): the card is charged whole, theirs goes back. Nothing while a card payment of the stay is asked whose it was
	(card_asks): that is answered first, on the booking. Nothing either once the desk charged it outside Kamra's
	bills (Caja Mayor, channel_payments.card_paid_outside): check-out settles it (HR-553e)."""
	from kamra.channel_payments import ENDED, card_asks, card_due_today, card_first, card_paid_outside, outside_asks
	due = card_due_today(res)
	if due > 0 and (card_asks(res) or outside_asks(res) or card_paid_outside(res)):
		return 0.0
	if res.status in (*ENDED, "Checked Out") and not card_first(res):
		return max(0.0, min(due, flt(folio.balance)))
	return due


def _guest_left(res, folio) -> float | None:
	"""What the guest still has to pay of a stay the platform's virtual card pays:
	all that is left of it (stay_account) but the card's part, charged or not, and
	what the stay's other bills ask for. None on any other stay, on one whose bill
	cannot be worked out, and on a bill that is not the one check-out charges the
	card on (checkout.checkout_context): its balance says it."""
	from kamra.channel_payments import VIRTUAL_CARD, guest_part, paid_outside_now
	if res.get("ota_collect") != VIRTUAL_CARD:
		return None
	bills = frappe.get_all("Folio", filters={"reservation": res.name, "folio_type": "Guest", "status": ("!=", "Closed")},
	                       fields=["name", "balance"], order_by="creation asc")
	account = stay_account(res.name, with_group=False) if bills and bills[0].name == folio.name else None
	if not account:
		return None
	left = max(0.0, round(guest_part(res, account["due"]) - sum(max(0.0, flt(b.balance)) for b in bills[1:]), 2))
	# nor what another room's money in Caja Mayor pays of it, which a link refuses to ask (97G)
	return min(left, outside["left"]) if left and (outside := paid_outside_now(res)) else left


def _folio_statement(lines: list, payments: list) -> list[dict]:
	"""Charges and payments in date order with a running balance: charges
	(with tax) and refunds in `charges`, payments, allowances and reversals
	in `credits`."""
	rows = []
	for ln in lines:
		total = round(float(ln["total"] or 0), 2)
		rows.append((ln["posting_date"], 0, {
			"date": ln["posting_date"], "row": ln["row"], "kind": "Charge",
			"charge_type": ln["charge_type"], "description": ln["description"],
			"reference": ln.get("corrects_row"), "method": None,
			"transaction_code": ln["transaction_code"], "gl_code": ln["gl_code"],
			"charges": max(total, 0), "credits": max(-total, 0),
			"tax": round(float(ln["gst_amount"] or 0), 2)}))
	for p in payments:
		amt = round(float(p["amount"] or 0), 2)
		rows.append((p["posting_date"], 1, {
			"date": p["posting_date"], "row": p["row"], "kind": p["payment_kind"],
			"charge_type": None, "description": f"{p['payment_kind']} {p['mode'] or ''}".strip(),
			"reference": p["reference"], "method": p["mode"],
			"transaction_code": p["transaction_code"], "gl_code": p["gl_code"],
			"charges": max(-amt, 0), "credits": max(amt, 0), "tax": 0.0}))
	balance, out = 0.0, []
	for _d, _o, r in sorted(rows, key=lambda x: (x[0], x[1])):
		balance = round(balance + r["charges"] - r["credits"], 2)
		out.append({**r, "balance": balance})
	return out


def _folio_allocations(folio: str) -> list[dict]:
	"""Company payments (city ledger) that cleared this bill, and how much
	of each."""
	by_payment: dict[str, float] = {}
	for e in frappe.get_all("Folio Ledger Entry", filters={
			"folio": folio, "source_doctype": "City Ledger Entry"},
			fields=["source_name", "credit", "debit"]):
		by_payment[e.source_name] = by_payment.get(e.source_name, 0.0) + \
			float(e.credit or 0) - float(e.debit or 0)
	if not by_payment:
		return []
	cle = {c.name: c for c in frappe.get_all(
		"City Ledger Entry", filters={"name": ("in", list(by_payment)), "kind": "Payment"},
		fields=["name", "account", "posting_date", "reference"])}
	return [{"payment": n, "account": cle[n].account,
	         "posting_date": str(cle[n].posting_date),
	         "reference": cle[n].reference, "amount": round(a, 2)}
	        for n, a in by_payment.items() if n in cle and abs(a) > 0.005]


def _invoice_guest(res) -> dict:
	"""Who the bill is addressed to, as the guest register knows them -
	nationality included, because a foreign guest's invoice needs it and
	so does the police report."""
	g = frappe.db.get_value(
		"Guest", res.guest,
		["full_name", "phone", "email", "nationality", "address_line",
		 "city", "id_type", "id_number"], as_dict=True) or {}
	return {
		"guest_id": res.guest,
		"name": g.get("full_name") or res.guest_name,
		"phone": g.get("phone"), "email": g.get("email"),
		"nationality": g.get("nationality"),
		"address": ", ".join(filter(None, [g.get("address_line"), g.get("city")])),  # nosemgrep: frappe-no-functional-code -- drops empty address parts
		"id_type": g.get("id_type"),
	}


@frappe.whitelist()
@require_perm("Night Audit Run", "run_audit")
@retry_lost_race(turn=asked_property)
def run_night_audit(property: str, business_date: str | None = None,
                    acknowledge=None, note: str | None = None):
	"""Close the current business date. Refused while a blocking pre-check
	(kamra.night_audit.night_audit_precheck) has items, unless each is
	listed in `acknowledge` (check keys) with a `note` giving the reason."""
	# Night audit is a front-desk / night-auditor ritual, not admin-only.
	from kamra.folio import run_night_audit as _run
	from kamra.night_audit import record_run
	return record_run(property, "Manual", lambda: _run(
		property, business_date, acknowledge=acknowledge, note=note, mode="manual"))


@frappe.whitelist()
@require_perm("Night Audit Run", "configure")
def gstr1_rows(from_date: str, to_date: str, property: str | None = None):
	"""Invoice-level rows for a GSTR-1 style export (v0: B2C summary).
	Filter by property - each GSTIN files its own return. The return is the
	India pack's: a property elsewhere is refused, and without a property
	only the user's India properties are included."""
	from kamra import localization as loc
	if property:
		return loc.tax_return_rows(loc.pack_for(property), property,
		                           from_date, to_date)
	scope = _property_scope()
	names = scope[1] if scope else frappe.get_all("Property", pluck="name")
	india = loc.pack_for_country("India")
	return loc.tax_return_rows(india, [p for p in names if loc.pack_for(p) is india],
	                           from_date, to_date)


@frappe.whitelist()
@require_perm("Guest", "handle_guests")
def guests_with_stats(search: str | None = None):
	"""Guest list with stay stats - the CRM index."""
	from kamra.authz import guest_scope_sql
	scope_sql, params = guest_scope_sql("g")
	where = f"WHERE {scope_sql}"
	join_scope = (" AND r.property IN %(scope_properties)s"
	              if "scope_properties" in params else "")
	if search:
		where += " AND (g.full_name LIKE %(q)s OR g.phone LIKE %(q)s)"
		params["q"] = f"%{search}%"
	return frappe.db.sql(  # nosemgrep: frappe-sql-format-injection -- values are parameterized; interpolated text is a constant or whitelisted identifier, not user input
		f"""
		SELECT
			g.name, g.full_name, g.phone, g.email, g.vip,
			COUNT(r.name) AS bookings,
			SUM(CASE WHEN r.status IN ('Checked In','Checked Out') THEN 1 ELSE 0 END) AS stays,
			COALESCE(SUM(CASE WHEN r.status IN ('Confirmed','Checked In','Checked Out') THEN r.nights ELSE 0 END), 0) AS nights,
			COALESCE(SUM(CASE WHEN r.status IN ('Confirmed','Checked In','Checked Out') THEN r.amount_after_tax ELSE 0 END), 0) AS lifetime_value,
			MAX(r.check_in_date) AS last_stay
		FROM `tabGuest` g
		LEFT JOIN `tabReservation` r ON r.guest = g.name{join_scope}
		{where}
		GROUP BY g.name
		ORDER BY lifetime_value DESC, g.modified DESC
		LIMIT 200
		""",
		params,
		as_dict=True,
	)


@frappe.whitelist()
@require_perm("Guest", "handle_guests")
def guest_search(q: str):
	"""Typeahead for attaching a booking to an existing profile."""
	q = (q or "").strip()
	if len(q) < 2:
		return []
	from kamra.authz import guest_scope_sql
	scope_sql, params = guest_scope_sql("g")
	params["q"] = f"%{q}%"
	return frappe.db.sql(  # nosemgrep: frappe-sql-format-injection -- values are parameterized; the interpolated scope clause is a constant from authz
		f"""
		SELECT g.name, g.full_name, g.phone, g.email, g.vip, g.blacklisted,
		       g.blacklist_reason,
		       COUNT(r.name) AS stays, MAX(r.check_in_date) AS last_stay
		FROM `tabGuest` g
		LEFT JOIN `tabReservation` r
		       ON r.guest = g.name AND r.status IN ('Checked In', 'Checked Out')
		WHERE (g.full_name LIKE %(q)s OR g.phone LIKE %(q)s) AND {scope_sql}
		GROUP BY g.name
		ORDER BY stays DESC, g.modified DESC
		LIMIT 8
		""",
		params, as_dict=True,
	)


@frappe.whitelist()
@require_perm("Guest", "handle_guests")
def guest_alert(guest: str | None = None, phone: str | None = None,
                property: str | None = None):
	"""Is the guest a booking would attach to blacklisted? The desk asks
	before booking so the warning shows up front, not as a refusal at the
	end. The chosen profile, else the profile with this phone number (which
	create_booking reuses only when the typed name matches too). A
	blacklisted profile with the number comes first, as in create_booking,
	which refuses it even when another profile shares the phone; the
	property, when given, reads a local number with the hotel's country."""
	from kamra import phone as phone_mod
	if guest:
		name = guest
	elif phone:
		forms = phone_mod.matching(phone, property)
		name = (frappe.db.get_value("Guest", {"phone": forms, "blacklisted": 1})
		        or frappe.db.get_value("Guest", {"phone": forms}))
	else:
		name = None
	if not name:
		return {"guest": None, "blacklisted": 0, "blacklist_reason": None}
	g = frappe.db.get_value(
		"Guest", name, ["name", "full_name", "blacklisted", "blacklist_reason"],
		as_dict=True)
	if not g:
		return {"guest": None, "blacklisted": 0, "blacklist_reason": None}
	from kamra.authz import can_see_guest
	visible = can_see_guest(g.name)
	return {
		"guest": g.name if visible else None,
		"full_name": g.full_name if visible else None,
		"blacklisted": 1 if g.blacklisted else 0,
		"blacklist_reason": g.blacklist_reason if visible else None,
		"can_override": 1 if _is_admin() else 0,
	}


def _is_admin(user: str | None = None) -> bool:
	from kamra.authz import ADMIN
	return bool(set(ADMIN) & set(frappe.get_roles(user)))


@frappe.whitelist(methods=["POST"])
@require_perm("Guest", "configure", scope={"guest": "Guest"})
def set_guest_blacklist(guest: str, blacklisted: int, reason: str):
	"""Blacklist a guest, or lift it. Hotel Admin only; a reason is required
	either way and lands in the activity log with the before/after."""
	reason = (reason or "").strip()
	if not reason:
		frappe.throw(_("A reason is required."))
	flag = 1 if cint(blacklisted) else 0
	before = frappe.db.get_value(
		"Guest", guest, ["blacklisted", "blacklist_reason"], as_dict=True)
	if before is None:
		frappe.throw(_("Guest profile {0} not found.").format(guest))
	frappe.db.set_value("Guest", guest, {
		"blacklisted": flag,
		# the standing reason is the one that put them on the list
		"blacklist_reason": reason[:500] if flag else None,
	})
	last_property = frappe.db.get_value(
		"Reservation", {"guest": guest}, "property", order_by="creation desc")
	from kamra.savings import log_action
	log_action(
		action_type="guest_blacklisted" if flag else "guest_blacklist_removed",
		reference_doctype="Guest",
		reference_name=guest,
		property=last_property,
		rationale=reason,
		before_snapshot={"blacklisted": cint(before.blacklisted),
		                 "blacklist_reason": before.blacklist_reason},
		after_snapshot={"blacklisted": flag,
		                "blacklist_reason": reason if flag else None},
	)
	return {"guest": guest, "blacklisted": flag,
	        "blacklist_reason": reason if flag else None}


_GUEST_LINKS = [  # every doctype that points at a Guest
	("Reservation", "guest"), ("Folio", "guest"),
	("Service Ticket", "guest"), ("Lost And Found Item", "guest"),
	("Security Deposit", "guest"),
	("Venue Booking", "customer"),  # banquet uses customer, not guest
	("WhatsApp Message", "guest"), ("Assistant Conversation", "guest"),
]


@frappe.whitelist()
@require_perm("Guest", "configure", scope={"source": "Guest", "target": "Guest"})
def merge_guests(source: str, target: str):
	"""Merge a duplicate profile into the surviving one: every linked
	document is repointed, missing contact fields are copied over, and
	the duplicate is deleted. Money is untouched - folios keep their
	lines and totals."""
	if source == target:
		frappe.throw(_("Pick two different profiles to merge."))
	# the merge repoints both guests' records chain-wide, so a property-limited
	# caller may merge only guests with no records at another property (the
	# scope check above passes on one shared property)
	from kamra.authz import restricted_properties
	allowed = restricted_properties()
	if allowed is not None:
		props = set()
		for dt in ("Reservation", "Folio"):
			props |= set(frappe.get_all(dt, filters={"guest": ("in", [source, target])},
			                            pluck="property", distinct=True))
		if props - allowed - {None, ""}:
			frappe.throw(_("One of these guests also has records at a property you "
			               "don't manage. Ask an admin with access to every property "
			               "to merge them."), frappe.PermissionError)
	src = frappe.get_doc("Guest", source)
	dst = frappe.get_doc("Guest", target)

	moved = {}
	for doctype, field in _GUEST_LINKS:
		if not frappe.db.exists("DocType", doctype):
			continue
		if not frappe.get_meta(doctype).has_field(field):
			continue
		rows = frappe.get_all(doctype, filters={field: source}, pluck="name")
		for name in rows:
			frappe.db.set_value(doctype, name, field, target,
			                    update_modified=False)
		if rows:
			moved[doctype] = len(rows)
	# denormalized guest_name on stays and bills follows the survivor
	for doctype in ("Reservation", "Folio"):
		frappe.db.sql(  # nosemgrep: frappe-sql-format-injection -- values are parameterized; interpolated text is a constant or whitelisted identifier, not user input
			f"UPDATE `tab{doctype}` SET guest_name = %s WHERE guest = %s",
			(dst.full_name, target))

	# fill the survivor's blanks from the duplicate; strictest flags win
	for field in ("phone", "email", "id_type", "id_number", "nationality",
	              "address_line", "city", "guest_notes"):
		if not dst.get(field) and src.get(field):
			dst.set(field, src.get(field))
	if src.vip:
		dst.vip = 1
	if src.blacklisted:
		dst.blacklisted = 1
		dst.blacklist_reason = dst.blacklist_reason or src.blacklist_reason
	dst.save(ignore_permissions=True)
	frappe.delete_doc("Guest", source, ignore_permissions=True)

	from kamra.savings import log_action
	log_action("merge_guests", "Guest", target,
	           rationale=f"Merged {source} into {target}: "
	                     + ", ".join(f"{k}×{v}" for k, v in moved.items()))
	return {"target": target, "moved": moved}


# The documents of ONE booking that name its guest, repointed when the booking
# changes guest. A WhatsApp message stays with the person it was sent to.
_BOOKING_GUEST_DOCS = ("Folio", "Security Deposit", "Service Ticket", "POS Order",
                       "Recreation Visit")
_GUEST_CHANGE_CLOSED = ("Checked In", "Checked Out", "Cancelled", "No Show")


def clear_old_guest_checkin(res) -> tuple[bool, list]:
	"""A booking still to arrive changes guest (the caller saves it): the
	pre-check-in link, form and signature of the old one must not carry over to
	the new one. Returns whether there was a form or a signature, and the people
	taken off the stay."""
	from kamra.checkin import _records
	if res.get("precheckin_token"):
		res.precheckin_token = frappe.generate_hash(length=32)
	steps = _records(res)
	card = steps.pop("registration_card", None)  # signed at the desk, on screen or on paper
	if card:
		res.checkin_steps = json.dumps(steps, sort_keys=True) if steps else None
	had = bool(card or res.get("precheckin_signature") or res.get("precheckin_status") in ("Submitted", "Verified"))
	if had:
		res.update({"precheckin_status": "Not Started", "precheckin_on": None,
		            "precheckin_signature": None, "precheckin_consent": 0,
		            "precheckin_verified_by": None, "precheckin_verified_on": None})
	res.precheckin_link_sent = None
	res.guest_card_last4 = None  # the old guest's card (kamra.guest_card)
	# the people the old guest listed in online check-in leave with them, unless
	# the desk has since confirmed one at the counter (an age, an ID scan or a
	# photo): that person is here, and an age also decides who stays free
	def only_listed_online(o):
		return o.get("from_precheckin") and not (o.age or o.get("id_file") or o.get("photo"))
	left = [o for o in res.get("occupants") or [] if only_listed_online(o)]
	if left:
		res.set("occupants", [o for o in res.get("occupants") if not only_listed_online(o)])
	return had, left


def drop_old_guest_scan(res) -> tuple[bool, bool]:
	"""The ID scan the old guest handed in for this booking leaves with them: the
	file and its fields (the scan hangs off the booking, so it would otherwise
	stay on the new person's stay, and on their bill). After the booking was
	saved with its new guest. Returns whether there was one, and whether its file
	is gone: the fields always are."""
	from kamra.id_documents import DOC_FIELD, _existing, discard_id_document
	if not (res.get(DOC_FIELD) or res.get("id_document_discarded") or _existing(res.name)):
		return False, True
	discard_id_document(res.name)  # logs and carries on when Frappe cannot delete the file
	# not "discarded after verification": the new guest has no scan yet
	gone = {DOC_FIELD: None, "id_document_source": None, "id_document_on": None, "id_document_discarded": 0}
	frappe.db.set_value("Reservation", res.name, gone, update_modified=False)
	res.update(gone)
	return True, not _existing(res.name)


@frappe.whitelist(methods=["POST"])
@require_perm("Reservation", "handle_stays")
@retry_lost_race(turn=stay_property)
def change_booking_guest(reservation: str, guest: str | None = None,
                         guest_name: str | None = None, phone: str | None = None,
                         reason: str | None = None,
                         blacklist_override_reason: str | None = None) -> dict:
	"""A different person turns up for a booking made under someone else's
	name or number: move the booking to them, before check-in.

	Pass `guest` (an existing profile) or `guest_name` + `phone` (a new
	person). A new name and phone that match an existing profile reuse it, as
	a booking does; otherwise a new profile is made. (A typed number that is
	blacklisted is refused, without naming the profile to someone who may not
	see it; a Hotel Admin's reason books the name typed.) The booking, and its own
	folio, deposits, tickets and orders, now name the new guest and nothing
	else changes: the old profile and its other stays are untouched, folio
	lines and totals stay, the ID documents and photos stay with the old
	profile, and WhatsApp messages already sent stay with the person they went
	to. A pre-check-in link or form the old guest already used is cleared, and
	so is the ID scan they uploaded for this booking (the file is deleted), so
	their link stops working and the new guest starts again. People they listed
	in online check-in are removed from the stay, unless the desk has since
	confirmed one (an age, an ID scan or a photo).

	Refused once the guest has checked in, checked out or the booking is
	cancelled, and for a blacklisted guest unless a Hotel Admin gives a
	reason (`blacklist_override_reason`). The change is commented on the
	booking and logged."""
	from kamra.authz import can_see_guest, hidden_blacklist_message
	from kamra.crs import assert_property_access
	from kamra.savings import log_action
	res = frappe.get_doc("Reservation", reservation)
	assert_property_access(res.property)
	if res.status in _GUEST_CHANGE_CLOSED:
		frappe.throw(_("The guest can only be changed before check-in. This booking is {0}.")
		             .format(_(res.status, context="reservation status").lower()))
	old = res.guest
	profiles_before = frappe.db.count("Guest")
	if guest:
		if not frappe.db.exists("Guest", guest):
			frappe.throw(_("Guest {0} was not found.").format(guest))
		new = guest
	else:
		name = (guest_name or "").strip()
		if not name:
			frappe.throw(_("Type the new guest's name, or pick an existing guest."))
		new = _guest_for_booking(name, phone, res.property, blacklist_override_reason)
	if new == old:
		frappe.throw(_("That is already the guest on this booking."))
	flagged, why = frappe.db.get_value("Guest", new, ["blacklisted", "blacklist_reason"]) or (0, None)
	if flagged:
		if not (blacklist_override_reason or "").strip():
			frappe.throw(
				_("Guest {0} is blacklisted{1}. Only a Hotel Admin can book a "
				  "blacklisted guest, with a reason.").format(
					frappe.db.get_value("Guest", new, "full_name"), f" - {why}" if why else "")
				if can_see_guest(new) else hidden_blacklist_message(),
				title=_("Blacklisted guest"))
		_blacklist_gate(new, res.property, blacklist_override_reason)

	was = (res.guest_name, frappe.db.get_value("Guest", old, "phone") if old else None)
	now = frappe.db.get_value("Guest", new, ["full_name", "phone"], as_dict=True)
	res.guest, res.guest_name = new, now.full_name
	_signed, left = clear_old_guest_checkin(res)
	res.save(ignore_permissions=True)
	if not drop_old_guest_scan(res)[1]:
		frappe.throw(_("The old guest's ID scan could not be removed, so the guest was not "
		               "changed. Try again."))

	moved = {}
	for doctype in _BOOKING_GUEST_DOCS if old else ():
		meta = frappe.get_meta(doctype)
		if not (meta.has_field("guest") and meta.has_field("reservation")):
			continue
		values = {"guest": new}
		if meta.has_field("guest_name"):
			values["guest_name"] = now.full_name
		rows = frappe.get_all(doctype, filters={"reservation": res.name, "guest": old}, pluck="name")
		for row in rows:
			frappe.db.set_value(doctype, row, values, update_modified=False)
		if rows:
			moved[doctype] = len(rows)

	def who(name, number):
		return f"{name} ({number})" if number else (name or "-")
	text = _("Guest changed from {0} to {1}.", lang=kept_lang()).format(who(*was), who(now.full_name, now.phone))
	if left:
		text += " " + _("People listed in online check-in and removed: {0}.", lang=kept_lang()).format(len(left))
	note = (reason or "").strip()
	res.add_comment("Comment", text + (f" {_('Reason', lang=kept_lang())}: {note}" if note else ""))
	log_action("change_booking_guest", "Reservation", res.name, res.property,
	           rationale=f"{who(*was)} -> {who(now.full_name, now.phone)}"
	                     + (f"; {note}" if note else "")
	                     + ("; moved " + ", ".join(f"{k}x{v}" for k, v in moved.items()) if moved else "")
	                     + (f"; removed {len(left)} listed in online check-in" if left else ""))
	return {"ok": True, "guest": new, "guest_name": now.full_name,
	        "new_profile": frappe.db.count("Guest") > profiles_before, "moved": moved,
	        "removed_occupants": len(left)}


@frappe.whitelist()
@require_perm("Guest", "configure", scope={"guest": "Guest"})
def anonymize_guest(guest: str):
	"""Right to erasure (DPDP s.12): see kamra.privacy.erase_guest. Stays
	and bills stay for the books. Irreversible."""
	from kamra.privacy import erase_guest

	return erase_guest(guest, reason="request")


@frappe.whitelist()
@require_perm("Guest", "handle_guests", scope={"guest": "Guest"})
def guest_journey(guest: str):
	"""One guest's full story: profile, stats, chronological timeline.
	This is the CRM detail view - and the context an AI concierge loads
	before speaking to a returning guest."""
	from kamra.guest_documents import guest_documents
	from kamra.localization import money_text

	doc = frappe.get_doc("Guest", guest)

	filters = {"guest": guest}
	scope = _property_scope()
	if scope:  # a restricted user sees only the stays at their properties
		filters["property"] = scope
	reservations = frappe.get_all(
		"Reservation",
		filters=filters,
		fields=[
			"name", "status", "source", "channel", "room", "room_type",
			"check_in_date", "check_out_date", "nights", "adults", "children",
			"amount_after_tax", "discount_amount", "special_requests",
			"booking_type", "company", "creation",
			"actual_check_in", "actual_check_out", "property",
		],
		order_by="check_in_date desc",
	)

	# a booking still unpaid, or whose guest never came, is not spend
	live = [r for r in reservations if r.status in ("Confirmed", "Checked In", "Checked Out")]
	stats = {
		"bookings": len(reservations),
		"stays": sum(1 for r in reservations if r.status in ("Checked In", "Checked Out")),
		"nights": sum(r.nights or 0 for r in live),
		"lifetime_value": float(sum(r.amount_after_tax or 0 for r in live)),
		"first_seen": str(min((r.creation for r in reservations), default="")),
	}

	timeline = []
	for r in reservations:
		timeline.append({
			"ts": str(r.creation),
			"type": "booking",
			"title": f"Booked {r.room_type.split('-')[-1] if r.room_type else ''}"
			         f" · {r.nights} night{'s' if (r.nights or 0) != 1 else ''}",
			"detail": f"{r.check_in_date} → {r.check_out_date}"
			          f" · via {r.channel or r.source}"
			          + (f" · {r.company}" if r.company else ""),
			"amount": float(r.amount_after_tax or 0),
			"reference": r.name,
		})
		if r.actual_check_in:
			timeline.append({
				"ts": str(r.actual_check_in), "type": "check_in",
				"title": f"Checked in · Room {r.room.split('-')[-1] if r.room else '-'}",
				"detail": r.special_requests or "", "reference": r.name,
			})
		if r.actual_check_out:
			timeline.append({
				"ts": str(r.actual_check_out), "type": "check_out",
				"title": "Checked out",
				"detail": f"Folio {money_text(r.property, r.amount_after_tax)}",
				"reference": r.name,
			})
		if r.status == "Cancelled":
			timeline.append({
				"ts": str(r.creation), "type": "cancelled",
				"title": "Booking cancelled", "detail": r.name,
				"reference": r.name,
			})

	# agent touches on this guest's reservations
	res_names = [r.name for r in reservations]
	if res_names:
		for log in frappe.get_all(
			"Agent Action Log",
			filters={
				"reference_doctype": "Reservation",
				"reference_name": ("in", res_names),
			},
			fields=["creation", "agent_name", "actor", "action_type",
			        "rationale", "minutes_saved", "action_channel"],
			order_by="creation desc",
			limit=50,
		):
			# a person at the desk is the actor and leaves agent_name empty
			who = log.agent_name or (
				frappe.utils.get_fullname(log.actor) if log.actor else "") \
				or "Staff"
			what = (log.action_type or "").replace("_", " ")
			timeline.append({
				"ts": str(log.creation), "type": "agent",
				"title": f"{who} · {what[:1].upper()}{what[1:]}",
				"detail": log.rationale or "",
				"channel": log.action_channel,
			})

	timeline.sort(key=lambda e: e["ts"], reverse=True)

	return {
		"guest": {
			"name": doc.name, "full_name": doc.full_name,
			"first_name": doc.first_name, "phone": doc.phone,
			"email": doc.email, "vip": doc.vip,
			"nationality": doc.nationality, "id_type": doc.id_type,
			"id_number": doc.id_number,
			"id_place_of_issue": doc.get("id_place_of_issue"),
			"id_issue_date": str(doc.get("id_issue_date") or "") or None,
			"id_expiry_date": str(doc.get("id_expiry_date") or "") or None,
			"blacklisted": doc.get("blacklisted"),
			"blacklist_reason": doc.get("blacklist_reason"),
			"marketing_consent": doc.get("marketing_consent") or 0,
			"marketing_consent_date": doc.get("marketing_consent_date"),
			"marketing_consent_source": doc.get("marketing_consent_source"),
			"address": ", ".join(filter(None, [  # nosemgrep: frappe-no-functional-code -- filter(None, ...) drops empty address parts; equivalent to a comprehension
				doc.get("address_line"), doc.get("city")])),
			"notes": doc.guest_notes,
		},
		"stats": stats,
		"documents": guest_documents(guest, scope),
		"reservations": reservations,
		"timeline": timeline,
	}


def _currency_symbol(property: str | None) -> str:
	"""The property's currency symbol from its country pack."""
	if not property:
		return ""
	from kamra.localization import pack_for
	return pack_for(property).locale(
		frappe.get_cached_doc("Property", property)).get("currency_symbol", "")


def _property_scope():
	"""Filter value for a call that left `property` out: the user's own
	properties when they're restricted, else None (no filter)."""
	from kamra.authz import restricted_properties
	allowed = restricted_properties()
	return ("in", sorted(allowed)) if allowed is not None else None


@frappe.whitelist()
def my_properties():
	"""Properties the current user may work with. frappe.get_list applies
	User Permissions, so a property-restricted user sees only theirs."""
	return frappe.get_list(
		"Property",
		filters={"disabled": 0},
		fields=["name", "property_name", "city"],
		order_by="property_name asc",
	)


def _stay_balances(names: list, exact: bool = False, deposit_apart: bool = False) -> dict:
	"""What each stay costs, has paid and still owes - one rule set shared
	by the Today board and the reservation drawer so they never disagree. `due`
	is below 0 when the bill of a stay in house, or one that ended, is in credit.

	Only the Guest folio counts (summed, so a part-settled stay with a fresh
	folio still adds up). The group master is the company's bill and Extra /
	Company folios are routed elsewhere, so neither is this guest's balance;
	but a company with no credit is billed nothing: its folio is the guest's.

	- Checked In: the bill as it will stand at check-out, every night on it. A
	  stay whose payments are what it was sold at, extras included, owes nothing
	  and is not worked out night by night, unless `exact` or a company may take
	  part of it.
	- Checked Out / No Show / Cancelled with a Guest folio: the folio is the bill.
	- No Show / Cancelled with no folio: nothing is owed; any advance taken
	  is a refund due.
	- Confirmed with an early deposit folio: the booking total and the extras on
	  the folio (folio.extras_on_bills) are the bill, the folio holds what was paid.
	- Confirmed with no folio: the booking-time advance is all we know.
	  Where the platform's virtual card comes without its commission, that
	  commission is paid too (channel_payments._card_fee).
	- Not ended: the extras chosen at booking count before they are on the bill too
	  (folio.extras_to_bill), and what the bill charges beyond the booking's total
	  (folio.beyond_total), for what is owed does not change when it opens.
	- Confirmed, either way, of a company that pays on credit (folio.company_takes): its
	  part is `covered`, neither paid nor its guest's to pay. total = paid + covered + due.
	- In house or gone, the same, with what that company has on its bill
	  (_guest_folio_sums' on_credit), or on its group's (group_money.credit_split).
	- Confirmed, in a group whose bill pays it: its extras, and its part of what
	  the whole group has still to pay (kamra.group_money).
	  Paid is the money that came in for it (Position.paid_split); what the main
	  room or a company on credit still pays for it is `covered`; of `due`, its
	  part of what the group lacks is `group_share` (the rest is its own bill's).
	- Checked In or Out, in a group whose bill pays it: its own bill; what the group
	  still owes, if this room's check-out does not ask for it, is `group_owes`: every
	  screen that shows the stay's balance says it, for the room's own may be 0.
	- The last of them to leave settles the group's bill: it is in its figures, and
	  `group_part` says how much of `due` it is (below 0, what the group has over).
	- Checked In whose bill could not be worked out now (a row another writer
	  held, _checkout_projection): `unknown`, with the posted figures, which
	  miss the nights still to come; the screens show no figure for it.
	- A channel booking the platform collected (ota_collect "OTA", HR-380),
	  before it is checked in: what the platform took is paid, and what the guest
	  paid here; an advance taken for the platform's money is that same money,
	  counted once (_platform_line). The extras are left, and the tax the guest's document added to
	  the total since. In house, its folio is the bill (the check-in posts the
	  platform's payment on it).

	`guest_back`: of a stay a platform collects, itself or with its card, what its guest paid here
	of their own and no longer owes (channel_payments.party_back);
	`back_now`, what of it does not wait for that card, which did not go through.

	`deposit_apart`: a security deposit held on the bill pays nothing of it (the
	check-in, which shows it on its own line: it is held to be given back)."""
	names = list({n for n in names if n})
	if not names:
		return {}
	resv = {r.name: r for r in frappe.get_all(
		"Reservation", filters={"name": ("in", names)},
		fields=["name", "status", "amount_after_tax", "advance_paid",
		        "check_out_date", "ota_collect", "channel", "ota_sent", "group_booking", "company", "property",
		        "over_capacity_charge", "pets", "quote_snapshot", "ota_card_left_on"])}
	folios = _guest_folio_sums(names)
	# the rooms their group's bill pays (kamra.group_money)
	from kamra.group_money import LIVE as IN_GROUP_LIVE
	from kamra.group_money import ROUNDING, position_in_the_end
	groups = {g: position_in_the_end(g) for g in {r.group_booking for r in resv.values() if r.group_booking}}
	by_group = {n: groups[r.group_booking] for n, r in resv.items()
	            if r.group_booking and n in groups[r.group_booking].covered}
	# A guest due out has nights the night audit has not posted yet;
	# check-out posts them before it counts what is owed, so the board does
	# the same (and throws the postings away) rather than show a balance
	# that check-out then refuses.
	from kamra.folio import beyond_total, company_takes, extras_on_bills, extras_to_bill
	from kamra.ledger import home_currency
	from kamra.pricing import advance_digits
	for r in resv.values():
		if r.status not in ("Checked Out", "No Show", "Cancelled"):
			r.amount_after_tax = flt(r.amount_after_tax) + beyond_total(r)
	extras = extras_on_bills([n for n in folios if resv[n].status not in (
		"Checked Out", "No Show", "Cancelled")])
	to_bill = extras_to_bill([n for n, r in resv.items() if r.status not in (
		"Checked In", "Checked Out", "No Show", "Cancelled")])
	for n, x in to_bill.items():
		extras[n] = extras.get(n, 0.0) + x
	today = getdate(nowdate())
	settled, unknown, moved = set(), set(), {}
	with _short_lock_waits() if any(r.status == "Checked In" for r in resv.values()) else nullcontext():
		for n, r in resv.items():
			if r.status != "Checked In":
				continue
			folio = folios.get(n)
			if folio and not exact and n not in by_group and not r.company and r.check_out_date and getdate(r.check_out_date) > today \
					and abs(flt(r.amount_after_tax) + extras.get(n, 0.0) - flt(folio.paid)) < 0.005:
				settled.add(n)
			else:  # one at a time: one that cannot be worked out does not spoil the rest
				got = _checkout_projection([n])
				if got or not folio:
					folios.update(got)
					if folio and n in got:  # what the check-out takes from its own bill to its group's (`for_others`, below)
						moved[n] = round(flt(folio.paid) - flt(got[n].paid), 2)
				else:  # a row another writer held: its posted figures miss the nights still to come
					unknown.add(n)
	if deposit_apart:
		for d in frappe.get_all("Security Deposit", filters={
				"reservation": ("in", list(folios) or [""]), "balance": (">", 0)}, fields=["reservation", "balance"]):
			row = folios[d.reservation]
			row.paid, row.due = float(row.paid) - float(d.balance), float(row.due) + float(d.balance)
	out, split, credit, shares = {}, {}, {}, {}  # split, credit, shares: paid_split, credit_split and _parts, once a group
	for name, res in resv.items():
		folio = folios.get(name)
		total_booked = float(res.amount_after_tax or 0)
		adv = float(res.advance_paid or 0)
		ended = res.status in ("No Show", "Cancelled")
		if name in settled:
			m = {"total": float(folio.paid), "paid": float(folio.paid), "due": 0.0,
			     "has_folio": True, "source": "folio"}
		elif folio and (ended or res.status in ("Checked In", "Checked Out")):
			# to the cent, as the rest (L68b-d-4): a bill keeps its lines' tax to the fraction of a cent (folio._recalculate),
			# and a stay whose lines are not its booking's total alone (what the hotel charges apart of a platform's sale)
			# is not rounded there (_booked_rounding): 66.67 + 10% and 44 apart are 117.337 on the bill
			digits = advance_digits(home_currency(res.property))
			m = {"total": round(float(folio.total), digits), "paid": round(float(folio.paid), digits),
			     "due": round(float(folio.due), digits), "has_folio": True, "source": "folio"}
			position = by_group.get(name)
			taken, company = _on_credit(name, folio, res.company, position, credit)
			if taken > ROUNDING:
				m.update(total=round(m["total"] + taken, 2), covered=taken, covered_by={"company": company})
		elif ended:
			m = {"total": 0.0, "paid": adv, "due": 0.0, "has_folio": False,
			     "source": "none"}
			if adv > 0:
				m["refund_due"] = adv
		elif res.ota_collect == "OTA":
			# an advance for the platform's money is that same money: counted once (checkin.py)
			from kamra.channel_payments import _platform_line, _reservation
			total = round(total_booked + extras.get(name, 0.0), 2)
			paid = round(max(0.0, _platform_line(_reservation(name)))
			             + (float(folio.paid) if folio else adv), 2)
			m = {"total": total, "paid": paid, "due": max(0.0, round(total - paid, 2)),
			     "has_folio": bool(folio), "source": "ota"}
		elif name in by_group and name in (left := by_group[name].due()):
			# paid is money that came in (group_money.paid_split), never what someone
			# else pays for it: `covered` is what the main room, or a company on
			# credit, still pays for this room; `for_others`, what the main room's
			# due holds of the others'. total = paid + covered + due, and
			# total + for_others = paid + due for the main room.
			position, due = by_group[name], round(left[name] + to_bill.get(name, 0.0), 2)
			total = round(total_booked + extras.get(name, 0.0), 2)
			main = name == position.main_name
			paid = round(min(split.setdefault(position.group, position.paid_split()).get(name, 0.0),
			                 max(0.0, total - (0.0 if main else due))), 2)
			# the extras on the group's bill a company on credit leaves to the main room are no part of its nights
			extra = position.asks() if main and position.on_credit else 0.0
			covered = max(0.0, round(total - paid - due + extra, 2))
			others = max(0.0, round(due - extra - (total - paid), 2)) + extra
			if covered <= ROUNDING:  # a cent of its nights, each rounded: nobody pays it
				paid, covered = round(paid + (covered if paid and not due else 0.0), 2), 0.0
			m = {"total": total, "paid": paid, "due": due, "has_folio": bool(folio), "source": "group",
			     "covered": covered}
			if main:
				m["for_others"] = others if others > ROUNDING else 0.0
			# of `due`, its part of what the group's bill lacks, not its own bill's (channel_payments._outside_in_groups)
			if position.group not in shares:
				shares[position.group] = position._parts()
			if (share := shares[position.group].get(name, 0.0)) > ROUNDING:
				m["group_share"] = share
				if position.outside_first():
					m["share_first"] = True  # what the others paid outside Kamra's bills pays it before their own extras
			if m["covered"] and position.on_credit:
				m["covered_by"] = {"company": position.company}
			elif m["covered"] and not main and position.main and position.main.status in IN_GROUP_LIVE:
				m["covered_by"] = {"reservation": position.main_name}
		else:
			digits = advance_digits(home_currency(res.property))  # a dinar has three
			total, paid = round(total_booked + extras.get(name, 0.0), digits), float(folio.paid) if folio else adv
			from kamra.channel_payments import _card_fee, _reservation, platform_keeps
			if res.ota_collect == "Virtual card" or platform_keeps(res):
				# the commission the platform kept, on the bill from the check-in on
				paid = round(paid + _card_fee(_reservation(name)), digits)
			m = {"total": total, "paid": paid, "due": max(0.0, round(total - paid, digits)),
			     "has_folio": bool(folio), "source": "booking"}
			if m["due"] and (res.company or res.group_booking) and res.status not in ("Checked In", "Checked Out") \
					and (covered := min(m["due"], company_takes(name))):
				m.update(due=round(m["due"] - covered, 2), covered=covered, covered_by={
					"company": res.company or groups[res.group_booking].company})
		if res.group_booking and res.status in IN_GROUP_LIVE and name not in by_group \
				and name == (position := groups[res.group_booking]).main_name:
			# the main room, its nights a platform's: of what it has in its favour, what pays the others' (they say so) is
			# not to give back; its check-out takes it to the group's bill (group_money.main_leaves, 69A)
			# In house, less what the figures above already took to that bill (the projection moves it once the bill is open,
			# as the first night will): taken off twice, every screen asked, from the check-in to that night, for 100 the
			# check-out does not ask, and gave back less than it does (69I)
			# `moved_ahead`: that part, for who reads what of the stay the card's own movement in Caja Mayor pays (_outside_in_groups)
			if (gone := min(max(0.0, moved.get(name, 0.0)), max(0.0, flt(position.ahead.get(name))))) > 0:
				m["moved_ahead"] = gone
			if (x := round(flt(position.ahead.get(name)) - max(0.0, moved.get(name, 0.0)), 2)) > 0:
				m["for_others"] = x
				if m["due"] < 0:
					m["due"] = min(0.0, round(m["due"] + x, 2))
			# and with that bill open, what it still lacks: the check-out pays it too with what the virtual card charged
			# outside Kamra's bills leaves over here (channel_payments._paid_outside)
			if position.bill and position.bill.name and (lacks := position.lacks()) > ROUNDING:
				m["bill_lacks"] = lacks
		if res.group_booking and res.status in ("Checked In", "Checked Out"):
			if res.status == "Checked In" and (bill := groups[res.group_booking].settles(name)):
				# the last room of its group to leave: the group's bill is settled with it
				m = {**m, "total": round(m["total"] + max(0.0, bill), 2), "due": round(m["due"] + bill, 2), "group_part": bill}
				if bill < 0:  # also of a room the group's bill pays: its own bill is still its guest's to pay (69I)
					m["group_over"] = -bill  # the list of what to give back tells it on its own (channel_payments._with_held)
			elif name in by_group and (lacks := by_group[name].unpaid()) > ROUNDING:
				m["group_owes"] = lacks  # its own bill may be paid, its group's is not: not "Paid"
		if name in unknown:
			m["unknown"] = True
		out[name] = m
	from kamra.channel_payments import PAID_TO_PLATFORM, back_now, left_uncharged, party_back
	for name, r in resv.items():
		if left_uncharged(r):  # left with its virtual card to charge, paid by the guest: what channel_payments.card_pending asks
			out[name]["card_left"] = 1
	for name, back in party_back([n for n, r in resv.items() if r.ota_collect in PAID_TO_PLATFORM]).items():
		out[name]["guest_back"] = back
		if now := back_now(name):
			out[name]["back_now"] = now
	return out


def _on_credit(name: str, folio, company: str | None, position, splits: dict) -> tuple[float, str | None]:
	"""(what a company takes on credit of a stay in house or gone, which company):
	its own, what is on its bill (`folio`, _guest_folio_sums); its group's
	(`position`, when the group's bill pays its nights), its part of that bill."""
	if (own := flt(folio.on_credit)) > 0:
		return round(own, 2), company
	if not position or not position.on_credit:
		return 0.0, None
	if position.group not in splits:
		splits[position.group] = position.credit_split()
	return splits[position.group].get(name, 0.0), position.company


def _guest_folio_sums(names: list) -> dict:
	"""Guest-folio total / paid / balance per reservation. With it goes the Company
	folio of a stay whose company has no credit: check-out asks the guest for it
	(ledger.company_payer_of); what that company took on credit before is neither
	the guest's nor paid by them. `on_credit`: what a company that has credit owes on
	its folio or, the stay ended, took with it to its account."""
	if not names:
		return {}
	return {row.reservation: row for row in frappe.db.sql(
		"""
		SELECT f.reservation,
		       COALESCE(SUM(IF(f.folio_type = 'Guest', f.grand_total, IF(c.credit_allowed, 0, f.grand_total - COALESCE(cc.amount, 0)))), 0) AS total,
		       COALESCE(SUM(IF(f.folio_type = 'Guest', f.payments_total, IF(c.credit_allowed, 0, f.payments_total - COALESCE(cc.amount, 0)))), 0) AS paid,
		       COALESCE(SUM(IF(f.folio_type = 'Guest' OR IFNULL(c.credit_allowed, 0) = 0, f.balance, 0)), 0) AS due,
		       GREATEST(0, COALESCE(SUM(IF(f.folio_type = 'Company' AND c.credit_allowed, f.balance + COALESCE(cc.amount, 0), 0)), 0)) AS on_credit
		FROM `tabFolio` f
		JOIN `tabReservation` r ON r.name = f.reservation
		LEFT JOIN `tabCorporate Account` c ON c.name = r.company
		LEFT JOIN (SELECT p.parent, SUM(p.amount) AS amount FROM `tabFolio Payment` p
		           JOIN `tabFolio` pf ON pf.name = p.parent AND p.parenttype = 'Folio'
		           WHERE p.mode = 'Company Credit' AND pf.folio_type = 'Company' AND pf.reservation IN %(names)s
		           GROUP BY p.parent) cc ON cc.parent = f.name
		WHERE f.reservation IN %(names)s
		  AND f.folio_type IN ('Guest', 'Company')
		GROUP BY f.reservation
		HAVING SUM(f.folio_type = 'Guest') > 0
		""",
		{"names": list(names)}, as_dict=True,
	)}


# how long a projection waits for a row another writer holds, in seconds:
# then it gives up and shows the posted figures instead of holding a read up
_PROJECTION_LOCK_WAIT = 1


@contextmanager
def _short_lock_waits():
	"""What is posted inside waits _PROJECTION_LOCK_WAIT at most for a row another writer holds; once for a whole list."""
	if frappe.flags.get("kamra_short_lock_waits"):
		yield
		return
	db = frappe.db
	wait = db.sql("SELECT @@SESSION.innodb_lock_wait_timeout")[0][0]
	db.sql(f"SET SESSION innodb_lock_wait_timeout = {_PROJECTION_LOCK_WAIT}")
	frappe.flags.kamra_short_lock_waits = True
	try:
		yield
	finally:
		frappe.flags.kamra_short_lock_waits = None
		db.sql(f"SET SESSION innodb_lock_wait_timeout = {int(wait)}")


def _a_lock_wait(db, e: Exception) -> bool:
	"""Whether `e` is a row another writer held: a deadlock or a lock wait that
	timed out. frappe.db.sql raises them as QueryDeadlockError /
	QueryTimeoutError, wrapping the driver's error, which the database's own
	checks (is_deadlocked, is_timedout) do not read."""
	if isinstance(e, (frappe.QueryDeadlockError, frappe.QueryTimeoutError)):
		return True
	cause = e.__cause__ if isinstance(e.__cause__, Exception) else e
	return bool(db.is_deadlocked(cause) or db.is_timedout(cause))


def _checkout_projection(names: list, docs: dict | None = None) -> dict:
	"""Guest-folio sums as they will stand at check-out: every remaining
	night posted by the same writer check-out uses (post_remaining_nights),
	inside a savepoint that is rolled back. Nothing is kept - not the
	charges, the ledger lines, nor the realtime pings their saves queue -
	so this is a read. Falls back to the posted figures on any error.

	A read must not fail nor hold others up for it: the postings wait at most
	_PROJECTION_LOCK_WAIT for a row another writer holds; in a request that
	only reads (kamra.reads), the whole transaction is rolled back
	after them, which also lets go at once of the rows they locked (a rollback
	to a savepoint keeps them until the request ends); and a deadlock, which
	makes the database undo the whole transaction and its savepoint, is worked
	out again and at worst costs the projection. A caller that had written
	something loses it in a deadlock, so its request still fails, as it must."""
	from kamra.channel_payments import one_load
	from kamra.reads import may_repeat, undo_everything

	read, attempt = undo_everything(), 1
	# what it posts is read as posted, not from a list's load (HR-541)
	with one_load(None), _short_lock_waits():
		while True:
			got, lost = _project_checkout(names, docs, read)
			if not (read and lost and may_repeat(attempt)):
				return got
			attempt += 1


def _project_checkout(names: list, docs: dict | None, read: bool) -> tuple[dict, bool]:
	"""_checkout_projection, once: what it gives, and whether it lost it to a
	row another writer held. `read`: nothing of the caller's to keep, the whole
	transaction is undone afterwards."""
	from kamra.folio import post_rate_lines, post_remaining_nights
	from kamra.reads import MEMORY, stay_doc, trial, undo_to

	db = frappe.db
	writes = db.transaction_writes
	queues = (db.before_commit, db.after_commit, db.after_rollback)
	saved = [list(q._functions) for q in queues]
	had_log = hasattr(frappe.local, "_realtime_log")
	saved_log = list(getattr(frappe.local, "_realtime_log", None) or [])
	sp = "kamra_checkout_projection"
	db.savepoint(sp)
	failed, note = None, None
	try:
		with trial(only_sums=True):
			for name in names:
				# `docs` carries a booking as it is about to be saved (new nightly prices),
				# with the lines that save would post for nights already billed
				doc = docs[name] if docs and name in docs else stay_doc(name)
				lines = doc.flags.get("rate_change_lines")
				if lines:
					post_rate_lines(doc, lines)
				post_remaining_nights(doc)
		return _guest_folio_sums(names), False
	except Exception as e:
		failed = e
		lost = _a_lock_wait(db, e)
		if not lost:
			# a row another writer holds is no error of the projection's: it falls back quietly
			from kamra.privacy import guest_traceback
			note = guest_traceback(("Reservation", names))
		return {}, lost
	finally:
		try:
			if read:
				db.rollback()
			else:
				undo_to(sp, writes)
		except Exception:
			# the database already undid the whole transaction (a deadlock)
			if not read:
				if failed is not None:
					raise failed from None
				raise
		finally:
			if known := frappe.flags.get(MEMORY):  # all it posted is undone: what the list read is so again
				known.undone()
			for q, fns in zip(queues, saved):
				q._functions.clear()
				q._functions.extend(fns)
			if had_log:
				frappe.local._realtime_log = saved_log
			elif hasattr(frappe.local, "_realtime_log"):
				del frappe.local._realtime_log
		if note:
			writes = db.transaction_writes
			frappe.log_error(title="Kamra: check-out balance projection", message=note)
			db.transaction_writes = writes  # the note is nothing the caller has to keep (kamra.reads.undo_everything)


def _stay_balance(reservation: str, deposit_apart: bool = False) -> dict:
	"""_stay_balances for one booking, to the cent."""
	return _stay_balances([reservation], exact=True, deposit_apart=deposit_apart).get(reservation) or {
		"total": 0.0, "paid": 0.0, "due": 0.0, "has_folio": False,
		"source": "none"}


def stay_account(reservation: str, with_group: bool = True) -> dict | None:
	"""{"total", "paid", "due"} of a booking now, extras included: what the drawer
	and the check-out say (_stay_balances). `covered`: what its group's main room, its
	group's money, or a company on credit (its group's or its own) pays of it: then it
	is not paid in full. In house: the bill as it will stand at check-out, with the
	nights still to be posted, and with the last room of a group what the group still
	owes; `own`: what of `due` is this room's own. None when that cannot be worked out.
	`with_group` off: only the room's own bill, whoever is the last of its group.
	What is over on the platform's virtual card is the card's: it pays nothing of it."""
	from kamra.channel_payments import _own_part, _paid_outside, over_on_card, paid_outside_shown
	money = _stay_balance(reservation)
	if with_group and flt(money.get("group_over")) > 0 \
			and "group_over" not in paid_outside_shown({reservation: money})[reservation]:
		# the last room of a group whose bill has money over: its check-out collects its own on its bill and gives that
		# back from the group's, not one with the other. Netted, a link asked nothing of the 44 it collects (L68c-d-1).
		# Only while it has something of its own to collect, as «Hoy» (paid_outside_shown, which keeps the group's on it
		# otherwise): with what the guest's money in Caja pays of their part at the check-out, «Pago» and the link asked
		# 7,33 the check-out does not collect (review 68u2, 🟡; 68N-10c)
		money = {**_own_part(money), "group_part": 0.0}
	res = frappe.db.get_value("Reservation", reservation, ["name", "status", "ota_collect", "group_booking"], as_dict=True) or frappe._dict()
	if res.status == "Checked In" and (money.get("unknown") or not money["has_folio"]):
		return None
	# what its group's money paid of others that left and no longer has, asked on this one: its check-out collects it with its
	# own, and a link may too (78C)
	asks = flt(_paid_outside({reservation: money})[reservation].get("outside_asks")) \
		if with_group and res.status == "Checked In" and res.group_booking else 0.0
	money = {**money, "due": round(flt(money["due"]) + asks, 2)} if asks else money
	over, owes = over_on_card(res, money)
	due, part, covered = owes if over else flt(money["due"]), flt(money.get("group_part")), flt(money.get("covered"))
	total, own = flt(money["total"]), {}
	if not with_group:
		total, due = total - max(0.0, part), due - part
	elif part > 0:
		own = {"own": round(max(0.0, min(due, due - part)), 2)}
	elif part < 0:  # the group has money over: it pays this room's own first
		covered += max(0.0, min(-part, due - part))
	elif asks:
		own = {"own": round(max(0.0, due - asks), 2)}
	return {"total": round(total, 2), "paid": round(flt(money["paid"]) - over, 2), "due": round(max(0.0, due), 2),
	        **({"covered": round(covered, 2)} if covered else {}), **own}


def stay_due(reservation: str) -> float | None:
	"""What the guest still has to pay for a booking now (stay_account)."""
	account = stay_account(reservation)
	return account["due"] if account else None


def _sends_precheckin_link() -> bool:
	"""Whether the user may hold a guest's self check-in link, which opens
	their data without a login: who may send it (send_precheckin_link)."""
	return bool(frappe.has_permission("Reservation", "handle_stays", ignore_share_permissions=True))


def _in_house_on(scope, date: str, today: str, fields: list) -> list:
	"""The stays in house on a day: now, or who stays that night, or stayed (front_desk_snapshot, and the people in
	them: kamra.house_people)."""
	filters = {"status": "Checked In"}
	if date != today:
		filters = {"check_in_date": ("<=", date), "check_out_date": (">=", date),
		           "status": ("in", LIVE_STATUSES if date > today else ("Checked In", "Checked Out"))}
	if scope:
		filters["property"] = scope
	rows = frappe.get_all("Reservation", filters=filters, fields=fields, order_by="room asc")
	if date != today:  # gone that morning, unless it was only for the day
		rows = [r for r in rows if getdate(r.check_out_date) > getdate(date) or r.check_in_date == r.check_out_date]
	return rows


@frappe.whitelist()
@require_perm("Property", "view_snapshot")
@reads_only
def front_desk_snapshot(property: str | None = None, date: str | None = None):
	"""Everything the front desk needs for one day, in one call. Today is the
	hotel's day (hotel_today): past midnight it is still the night that is
	ending. A booking waiting for its payment is an arrival too: it has its
	status and cannot check in until it is confirmed."""
	from kamra.business_date import get_business_date, hotel_today
	scope = property or _property_scope()
	today = hotel_today(scope if isinstance(scope, str) else None, nowdate())
	date = str(getdate(date or today))

	res_filters = {"check_in_date": date, "status": ("in", EXPECTED_STATUSES)}
	dep_filters = {"check_out_date": date, "status": "Checked In"}
	if date == today:
		# whoever was due before and is still expected, or still in house, is
		# an arrival or a departure of today too, as the night audit counts them
		res_filters["check_in_date"] = dep_filters["check_out_date"] = ("<=", date)
	room_filters = {}
	if scope:
		for flt in (res_filters, dep_filters, room_filters):
			flt["property"] = scope

	res_fields = [
		"name", "guest_name", "room_type", "room", "status", "source",
		"check_in_date", "check_out_date", "nights", "adults", "children",
		"special_requests", "channel", "precheckin_status", "eta",
		"precheckin_token", "booked_by_name", "booked_by_phone",
		"booker_relation", "contact_preference", "company",
	]

	arrivals = frappe.get_all(
		"Reservation", filters=res_filters, fields=res_fields,
		order_by="creation asc",
	)
	departures = frappe.get_all(
		"Reservation", filters=dep_filters, fields=res_fields,
		order_by="creation asc",
	)
	in_house = _in_house_on(scope, date, today, res_fields)

	# payment state per stay - the same rules as the reservation drawer
	all_rows = arrivals + departures + in_house
	from kamra.channel_payments import (Load, goes_back, guests_owe, held_of_the_board, one_load, paid_outside_shown,
	                                    with_left_in_caja, with_what_goes_back)
	# what the desk took outside the bills (Caja Mayor) is paid, as «Por cobrar» counts it (D-HR-172)
	# what each stay's helpers read of it is read once for all of them (one_load, HR-541)
	load, names = Load(), [r.name for r in all_rows]
	load.add(names)
	with one_load(load):
		balances = _stay_balances(names)
		shown = paid_outside_shown(balances)
		held = held_of_the_board(balances, shown)  # as the list of what is to give back and each page read them
		money = with_left_in_caja(with_what_goes_back(guests_owe(shown), balances, held))
		back = goes_back(held)  # what goes back to the guest: not just "Paid"
	rooms = frappe.get_all(
		"Room",
		filters=room_filters,
		fields=[
			"name", "room_number", "room_type", "floor",
			"housekeeping_status", "occupancy_status",
		],
		order_by="room_number asc",
	)
	types = {t.name: t.room_type_name for t in frappe.get_all(
		"Room Type", filters={"name": ("in", list({r.room_type for r in all_rows + rooms}) or [""])},
		fields=["name", "room_type_name"])}
	link = _sends_precheckin_link()
	for r in all_rows:
		if not link:
			r["precheckin_token"] = None
		r["room_type_name"] = types.get(r.room_type) or r.room_type
		m = money.get(r.name) or {}
		# a bill that could not be worked out now shows no figure rather than one that is not
		r["paid_total"] = None if m.get("unknown") else m.get("paid", 0.0)
		r["balance_due"] = None if m.get("unknown") else m.get("due", 0.0)
		r["covered"] = m.get("covered", 0.0)  # still to pay by its group's main room or company: not "Paid"
		r["covered_by"] = m.get("covered_by")
		r["group_owes"] = m.get("group_owes", 0.0)  # in house, what its group still owes: not "Paid" either
		r["to_give_back"] = back.get(r.name, 0.0)
	# a room held out of service today (Room Blocks), as the full board shows it
	block_filters = {"block_status": "Active", "from_date": ("<=", date), "to_date": (">", date)}
	if scope:
		block_filters["property"] = scope
	blocks = {}
	for b in frappe.get_all("Room Block", filters=block_filters,
	                        fields=["room", "reason", "to_date"], order_by="from_date asc"):
		blocks.setdefault(b.room, b)
	for r in rooms:
		b = blocks.get(r.name)
		r["block"] = {"reason": b.reason, "to_date": str(b.to_date)} if b else None
		r["room_type_name"] = types.get(r.room_type) or r.room_type  # under the number, as on the full board

	minutes = frappe.db.sql(
		"""
		SELECT COALESCE(SUM(minutes_saved), 0)
		FROM `tabAgent Action Log`
		WHERE DATE(creation) >= %(since)s
		""",
		{"since": add_days(date, -30)},
	)[0][0]

	return {
		"date": date,
		"today": today,
		# past midnight, a day ahead of `today` until the close: who leaves on it is in `in_house`, never in
		# `departures`, which other screens count (91D)
		"calendar_today": nowdate(),
		# an arrival due on or before it can be marked a no-show at the desk
		"business_date": str(get_business_date(property)) if property else None,
		"arrivals": arrivals,
		"departures": departures,
		"in_house": in_house,
		"rooms": rooms,
		"minutes_saved_30d": float(minutes or 0),
	}


@frappe.whitelist()
@require_perm("Reservation", "view_stays")
def find_reservations(property: str, query: str | None = None,
                      status: str | None = None, limit: int = 20):
	"""Search reservations by guest name, room number, or reference - optionally
	filtered by status. The way to resolve a room number or a name to an actual
	reservation before acting on it. The text is looked for as the lists of the
	panel do (kamra.reservation_search)."""
	filters = {"property": property}
	if status:
		filters["status"] = status
	found = None
	if query and query.strip():
		from kamra.reservation_search import matching
		found = matching(property, query, status, limit=int(limit or 20))
		filters["name"] = ("in", found or [""])
	rows = frappe.get_all(
		"Reservation",
		filters=filters,
		fields=[
			"name", "guest", "guest_name", "room", "room.room_number as room_number", "room_type", "status",
			"check_in_date", "check_out_date", "nights", "adults", "children",
			"amount_after_tax", "advance_paid",
		],
		order_by="check_in_date desc",
		limit=int(limit or 20),
	)
	return sorted(rows, key=lambda r: found.index(r.name)) if found else rows


@frappe.whitelist()
@require_perm("Folio", "find_invoices")
def find_invoices(property: str | None = None, query: str | None = None,
                  limit: int = 8):
	"""Resolve an invoice number (or partial) to its folio and stay, so the
	command palette can jump straight from 'INV-KDP-26-00042' to the bill.
	Without a property there is nothing to search: an empty list, not an
	error, so a caller without one leaves nothing in the error log."""
	q = (query or "").strip()
	if not q or not property:
		return []
	rows = frappe.get_all(
		"Folio",
		filters={"property": property, "invoice_number": ["like", f"%{q}%"]},
		fields=["name", "invoice_number", "reservation", "guest",
		        "guest_name", "grand_total", "status", "folio_type"],
		order_by="modified desc",
		limit=int(limit or 8),
	)
	return rows


STAY_INSTRUCTION_FOR = ("Front Desk", "Housekeeping", "F&B", "Concierge",
                         "Transport", "Maintenance", "Security")


def _stay_instruction_rows(reservation: str) -> list:
	return frappe.get_all(
		"Stay Instruction",
		filters={"parent": reservation, "parenttype": "Reservation",
		         "parentfield": "instructions"},
		fields=["name", "department", "instruction", "status", "done_by",
		        "done_on", "owner", "creation"],
		order_by="idx asc")


@frappe.whitelist()
@require_perm("Reservation", "follow_instructions")
def stay_instructions(reservation: str):
	"""The special instructions on a stay (a VIP amenity, a 6am wake-up, a
	no-feather pillow) - each for one department, Open until someone marks
	it Done."""
	if not frappe.db.exists("Reservation", reservation):
		frappe.throw(_("Reservation {0} not found.").format(reservation),
		             frappe.DoesNotExistError)
	return _stay_instruction_rows(reservation)


@frappe.whitelist(methods=["POST"])
@require_perm("Reservation", "handle_stays")
@retry_lost_race(turn=stay_property)
def add_stay_instruction(reservation: str, department: str, instruction: str):
	"""Add an instruction to a stay for one department. Written as its own
	child row so it never re-saves (and re-validates) the whole booking."""
	instruction = (instruction or "").strip()
	if not instruction:
		frappe.throw(_("Write the instruction."))
	if department not in STAY_INSTRUCTION_FOR:
		frappe.throw(_("Instruction must be for one of: {0}.").format(
			", ".join(STAY_INSTRUCTION_FOR)))
	res = frappe.db.get_value("Reservation", reservation,
	                          ["name", "property", "status"], as_dict=True)
	if not res:
		frappe.throw(_("Reservation {0} not found.").format(reservation),
		             frappe.DoesNotExistError)
	if res.status in ("Cancelled", "Checked Out", "No Show"):
		frappe.throw(_("This stay is {0} - no new instructions.").format(
			_(res.status, context="reservation status").lower()))
	idx = (frappe.db.sql(
		"""SELECT MAX(idx) FROM `tabStay Instruction`
		WHERE parent=%s AND parenttype='Reservation' AND parentfield='instructions'""",
		reservation)[0][0] or 0) + 1
	row = frappe.get_doc({
		"doctype": "Stay Instruction", "parent": reservation,
		"parenttype": "Reservation", "parentfield": "instructions",
		"idx": idx, "department": department,
		"instruction": instruction[:1000], "status": "Open",
	})
	row.db_insert()
	from kamra.savings import log_action
	log_action("stay_instruction", "Reservation", reservation, res.property,
	           rationale=f"{department}: {instruction[:120]}")
	return _stay_instruction_rows(reservation)


@frappe.whitelist(methods=["POST"])
@require_perm("Reservation", "follow_instructions")
def set_stay_instruction_status(reservation: str, row: str, status: str):
	"""Mark one instruction Done (stamping who and when), or reopen it."""
	if status not in ("Open", "Done"):
		frappe.throw(_("Status must be Open or Done."))
	if not frappe.db.exists("Stay Instruction", {
			"name": row, "parent": reservation, "parenttype": "Reservation"}):
		frappe.throw(_("That instruction is not on this stay."))
	done = status == "Done"
	text = frappe.db.get_value("Stay Instruction", row, "instruction") or ""
	frappe.db.set_value("Stay Instruction", row, {
		"status": status,
		"done_by": frappe.session.user if done else None,
		"done_on": now_datetime() if done else None,
	})
	from kamra.savings import log_action
	log_action("stay_instruction", "Reservation", reservation,
	           frappe.db.get_value("Reservation", reservation, "property"),
	           rationale=f"{status}: {text[:120]}")
	return _stay_instruction_rows(reservation)


def _checkin_backfill(res) -> list[dict]:
	"""Soft-required check-in steps still open (Checked In or Confirmed).
	Empty when nothing applies or everything is done / skipped."""
	if res.status not in ("Confirmed", "Checked In"):
		return []
	from kamra.checkin import evaluate, soft_pending
	steps, _ctx = evaluate(res)
	return [{"step": s["step_key"], "title": s["title"], "tip": s.get("tip") or ""}
	        for s in soft_pending(steps)]


@frappe.whitelist()
@require_perm("Reservation", "view_stays")
@reads_only
def reservation_detail(reservation: str):
	"""Everything about one booking in a single call - stay, money, guest,
	booker and the actions currently available. Powers the reservation drawer."""
	from kamra.business_date import get_business_date
	from kamra.id_documents import documents_on_file
	from kamra.kamra.doctype.reservation.reservation import uses_member_rooms
	res = frappe.get_doc("Reservation", reservation)

	# guest identity + stay history
	guest = None
	if res.guest:
		g = frappe.db.get_value(
			"Guest", res.guest,
			["name", "full_name", "phone", "email", "vip", "blacklisted"],
			as_dict=True,
		)
		if g:
			g["stays"] = frappe.db.count("Reservation", {
				"guest": res.guest, "status": ("in", ["Checked In", "Checked Out"])})
			g["last_stay"] = frappe.db.get_value(
				"Reservation", {"guest": res.guest, "status": "Checked Out",
				                "name": ("!=", res.name)},
				"check_out_date", order_by="check_out_date desc")
			guest = g

	from kamra.channel_payments import collection, over_on_card, paid_outside_shown
	from kamra.group_deposit import deposit_state as group_deposit_state
	from kamra.group_deposit import money_on_bill
	from kamra.guest_pays import guest_pays, voucher_of
	# «Pago» first: it asks for what it needs that is not at hand (the exchange rate of the guest's money in Caja, as the
	# check-out does), and the page's other figures then find it, the same from the first look (HR-553n)
	deposit = group_deposit_state(res)
	money = _stay_balance(res.name)
	# what the desk took outside the bills (Caja Mayor) is paid here as in «Hoy» and at check-out (D-HR-172);
	# the notice works it out from the bill's own figures (collection)
	shown = paid_outside_shown({res.name: money})[res.name]
	over, owes = over_on_card(res, shown)
	page_money = {**shown, "due": max(0.0, owes if over else shown["due"])}
	collected = collection(res, money)
	# the drawer's "Open folio" link - the newest guest folio (a
	# part-settled stay has several; the fresh one is the open one)
	folio = frappe.db.get_value(
		"Folio", {"reservation": reservation, "folio_type": "Guest"},
		["name"], as_dict=True, order_by="creation desc")

	booker = None
	if res.booked_by_name:
		booker = {
			"name": res.booked_by_name, "phone": res.booked_by_phone,
			"relation": res.booker_relation,
			"contact_preference": res.contact_preference,
		}

	cancellation = None
	if res.get("cancellation_number") or res.status == "Cancelled":
		cancellation = {
			"reason": res.get("cancellation_reason"),
			"note": res.get("cancellation_note"),
			"number": res.get("cancellation_number"),
			"fee": float(res.get("cancellation_fee") or 0),
			"cancelled_on": res.get("cancelled_on"),
		}

	# a stay in a group: the desk can check the whole group in from here
	group = None
	if res.get("group_booking"):
		group = {
			"name": res.group_booking,
			"group_name": frappe.db.get_value("Group Booking", res.group_booking, "group_name"),
			"rooms": frappe.db.count("Reservation", {
				"group_booking": res.group_booking,
				"status": ("in", ["Confirmed", "Pending Payment", "Checked In", "Checked Out"])}),
			"to_check_in": frappe.db.count("Reservation", {
				"group_booking": res.group_booking, "status": "Confirmed"}),
		}

	from kamra import localization as loc
	return {
		"name": res.name,
		"group": group,
		"status": res.status,
		"source": res.source,
		# where the guest lives, when the country taxes by it (None if not)
		"residence": loc.guest_residence(loc.pack_for(res.property), res.name),
		"channel": res.channel,
		"booking_type": res.booking_type,
		"property": res.property,
		"check_in_date": res.check_in_date,
		"check_out_date": res.check_out_date,
		"nights": res.nights,
		"adults": res.adults,
		"children": res.children,
		"room": res.room,
		"room_number": frappe.db.get_value("Room", res.room, "room_number") if res.room else None,
		"room_type": res.room_type,
		"room_type_name": frappe.db.get_value(
			"Room Type", res.room_type, "room_type_name") if res.room_type else None,
		# the plan's label ("Breakfast"), not its internal ID
		"meal_plan_name": (frappe.db.get_value(
			"Meal Plan", res.meal_plan, "label") or res.meal_plan)
			if res.meal_plan else None,
		"meal_plan": res.meal_plan,
		"rate_plan": res.rate_plan,
		"special_requests": res.special_requests,
		# what the guest asked for by message, still to do: a cot, a late arrival (HR-453)
		"open_requests": frappe.get_all("Service Ticket", filters={
			"reservation": res.name, "status": ("in", ("Open", "In Progress"))},
			fields=["name", "subject"], order_by="creation asc", limit=20),
		"eta": res.eta,
		"late_arrival": int(res.get("late_arrival") or 0),
		# who is in the room and when each arrived / left (names only here;
		# IDs stay on the registration card)
		"occupants": [{"full_name": o.full_name, "arrived_at": _dt(o.get("arrived_at")),
		               "left_at": _dt(o.get("left_at"))}
		              for o in (res.get("occupants") or [])],
		"booked_check_out_date": str(res.get("booked_check_out_date") or "") or None,
		"early_departure_reason": res.get("early_departure_reason"),
		# the nightly rates confirmed at booking - what the folio bills
		"night_rates": [
			{"date": str(n.stay_date), "rate": float(n.rate or 0),
			 "demand_premium_pct": float(n.demand_premium_pct or 0)}
			for n in res.stay_night_rows()],  # see Reservation.whole_price_change
		# what a voucher takes off them: the rates above are without it
		"voucher": voucher_of(res),
		"precheckin_status": res.precheckin_status,
		"precheckin_token": res.get("precheckin_token") if _sends_precheckin_link() else None,
		# when an unpaid hold lapses (reservation_state.expire_holds)
		"hold_expires_on": _dt(res.get("hold_expires_on"))
		if res.status in UNSECURED_STATUSES else None,
		# money on its group's bill: while there is any, it does not lapse
		"group_paid": money_on_bill(res.get("group_booking"))
		if res.status in UNSECURED_STATUSES else 0.0,
		# and on its own bills (reservation_state._keep_paid_hold reads the two): a
		# group's room shows as paid what its main room holds, which does not keep it
		"paid_on_bills": _paid_on_bills(res.name) if res.status in UNSECURED_STATUSES else 0.0,
		# the scan itself is never in this payload - id_document is only the
		# private path, fetched separately through id_document_image so one
		# role gate governs who ever sees the picture
		"id_document": res.get("id_document"),
		"documents": documents_on_file(res),
		"id_document_source": res.get("id_document_source"),
		"id_document_on": str(res.get("id_document_on") or "") or None,
		"id_document_discarded": res.get("id_document_discarded") or 0,
		"precheckin_verified_by": res.get("precheckin_verified_by"),
		"precheckin_verified_on": str(res.get("precheckin_verified_on") or "") or None,
		"amount_after_tax": float(res.amount_after_tax or 0),
		"advance_paid": float(res.advance_paid or 0),
		"company": res.company,
		"travel_agent": res.travel_agent,
		"folio_name": folio.name if folio else None,
		# what the guest is owed is the notice's (collection), never a due below 0
		"money": page_money,
		# who collects a channel booking and what is left to take or give
		# back (HR-380); None for any other booking
		"collection": collected,
		"deposit": {**deposit, "guest_pays": guest_pays(res, page_money, collected, deposit)},
		"security_deposit": _security_deposit_state(res),
		"guest": guest,
		"booker": booker,
		"cancellation": cancellation,
		"actions": {
			"can_check_in": res.status == "Confirmed" and (
				bool(res.room) or uses_member_rooms(res.property, res.room_type)),
			"can_check_out": res.status == "Checked In",
			"can_cancel": res.status in ("Confirmed", "Checked In", *CANCELS_FREE),
			# a booking waiting for its payment, confirmed by hand
			# (confirm_pending_reservation) before its hold lapses
			"can_confirm": res.status in UNSECURED_STATUSES,
			# an arrival due on or before the business date (eod_mark_no_show)
			"can_no_show": res.status == "Confirmed"
			and getdate(res.check_in_date) <= getdate(get_business_date(res.property)),
			"can_amend": res.status in AMENDABLE_STATUSES,
			# undo checkout: same business day only (reinstate_checkout)
			"can_reinstate": res.status == "Checked Out" and bool(res.get("check_out_business_date"))
			and str(res.check_out_business_date) == str(get_business_date(res.property)),
			# undo check-in: same business day, nothing new on the bill (reverse_check_in)
			"can_reverse_check_in": res.status == "Checked In"
			and not _reverse_check_in_blocker(res),
			# delete for real: admins, and only what holds nothing (delete_reservation);
			# the gateway is asked on delete, never here
			"can_delete": res.status in DELETABLE_STATUSES
			and frappe.has_permission("Reservation", "delete", ignore_share_permissions=True)
			and _delete_problem(res, ask_gateway=False) is None,
		},
		# Warnings are NOT capabilities, and they live apart on purpose. A
		# missing ID must never appear in `actions` - the guest is standing
		# at the desk with a physical card, and no arrival gets blocked over
		# an upload that didn't happen. The desk sees it and decides.
		"warnings": {
			"id_document_missing": not res.get("id_document")
			and not res.get("id_document_discarded"),
			"id_unverified": res.precheckin_status == "Submitted",
		},
		"checkin_backfill": _checkin_backfill(res),
	}


@frappe.whitelist(methods=["POST"])
@require_roles("Front Desk", "Hotel Admin")
@retry_lost_race(turn=stay_property)
def declare_residence(reservation: str, tax_resident=None):
	"""Where the guest lives, said before check-in (a phone booking, or one
	from an OTA), where the property's country taxes by it: tax_resident "1"
	lives there, "0" does not. The booking reprices its nights with it."""
	from kamra import localization as loc
	prop = frappe.db.get_value("Reservation", reservation, "property")
	if not prop:
		frappe.throw(_("Reservation {0} not found.").format(reservation))
	pack = loc.pack_for(prop)
	was = frappe.db.get_value("Reservation", reservation, ["amount_after_tax", "tax_amount"], as_dict=True)
	loc.declare_residence(pack, reservation, tax_resident)
	res = frappe.get_doc("Reservation", reservation)
	if res.status == "Pending Payment":
		# what the booking page still asks for follows the new total
		due = _advance_with_total(res, flt(was.amount_after_tax), flt(was.tax_amount))
		if due is not None and abs(due - flt(res.advance_due)) >= 0.005:
			res.db_set("advance_due", due)
	from kamra.payments import annul_outdated_links
	links = annul_outdated_links(res, was.amount_after_tax, refuse=True)
	return {**(loc.guest_residence(pack, reservation) or {}), "link_notice": links["notice"]}


@frappe.whitelist(methods=["POST"])
@require_perm("Reservation", "handle_stays")
@retry_lost_race
def upload_id_document(reservation: str, data: str):
	"""Capture the guest's ID at the counter, when they never uploaded one.

	Same storage as the guest path, different gate: there the token proves
	ownership, here @require_roles does. This exists so that "never block
	check-in" has somewhere to go - the desk flags a missing document, then
	fixes it in the same breath instead of turning the guest away."""
	from kamra.id_documents import store_id_document

	res = frappe.get_doc("Reservation", reservation)
	store_id_document(res, data, source="Desk")
	from kamra.savings import log_action
	log_action("id_document_capture", "Reservation", res.name, res.property,
	           minutes_saved=1,
	           rationale=f"ID captured at the desk for {res.guest_name}")
	return {"ok": True}


@frappe.whitelist()
@require_perm("Reservation", "handle_stays")
def id_document_image(reservation: str, row: str | None = None):
	"""The ID scan as a data URL, for the desk to eyeball: the main guest's or,
	with `row`, that occupant's.

	Why not just point an <img> at the /private/files/ URL: Frappe would
	authorise that through File.has_permission -> the Reservation's own
	doctype permissions. On a site whose Custom DocPerm rows omit Front Desk
	(as ours do - any custom perm on a doctype REPLACES all its standard
	perms), that check says no, and the desk gets a broken image while a
	Hotel Admin sees it. Kamra's authorization has always lived on the
	endpoint rather than the doctype (see authz.py), so the image is served
	the same way as everything else here: one gate, one rule, works for
	every role the app actually grants.
	"""
	import base64

	url = frappe.db.get_value("Stay Occupant", {
		"name": row, "parent": reservation, "parenttype": "Reservation"}, "id_file") if row \
		else frappe.db.get_value("Reservation", reservation, "id_document")
	if not url:
		frappe.throw(_("No ID document on this booking."))
	name = frappe.db.get_value("File", {
		"attached_to_doctype": "Reservation", "attached_to_name": reservation,
		**({"file_url": url} if row else {"attached_to_field": "id_document"}),
	})
	if not name:
		frappe.throw(_("That ID document is no longer stored."))
	content = frappe.get_doc("File", name).get_content(encodings=[])  # its bytes, also when it reads as text
	return {
		"data": "data:image/jpeg;base64," + base64.b64encode(content).decode(),
		"captured_on": str(frappe.db.get_value("Reservation", reservation,
		                                       "id_document_on") or ""),
	}


@frappe.whitelist(methods=["POST"])
@require_perm("Reservation", "handle_stays")
@retry_lost_race(turn=stay_property)
def save_special_requests(reservation: str, special_requests: str | None = None):
	"""The note of what the guest asked for, written on the booking's panel."""
	doc = frappe.get_doc("Reservation", reservation)
	doc.special_requests = special_requests
	doc.save(ignore_permissions=True)
	return {"reservation": doc.name, "special_requests": doc.special_requests}


@frappe.whitelist(methods=["POST"])
@require_perm("Reservation", "handle_stays")
@retry_lost_race(turn=stay_property)
def verify_precheckin(reservation: str):
	"""The desk has held the document against the human and agrees.

	This is the write that finally makes precheckin_status="Verified" real -
	the enum has existed since pre-arrival check-in shipped and no code path
	ever set it. precheckin_submit already refuses to touch a Verified
	booking, so the guest is locked out of rewriting a checked card the
	moment this lands; that guard was clearly written for this."""
	res = frappe.get_doc("Reservation", reservation)
	if res.precheckin_status != "Submitted":
		frappe.throw(_("Only a submitted pre-check-in can be verified."))
	frappe.db.set_value("Reservation", res.name, {
		"precheckin_status": "Verified",
		"precheckin_verified_by": frappe.session.user,
		"precheckin_verified_on": frappe.utils.now_datetime(),
	})
	from kamra.savings import log_action
	log_action("verify_precheckin", "Reservation", res.name, res.property,
	           minutes_saved=2,
	           rationale=f"Desk verified {res.guest_name}'s ID against the document")
	return {"ok": True, "status": "Verified"}


@frappe.whitelist()
@require_perm("Reservation", "check_in_out")
def checkin_context(reservation: str):
	"""Everything the check-in flow needs in one round trip: how complete
	the guest's registration is, the assigned room - or the allocator's
	suggestion plus every room the desk may hand over instead."""
	res = frappe.get_doc("Reservation", reservation)
	guest = frappe.get_doc("Guest", res.guest) if res.guest else None

	room_assigned = None
	if res.room:
		room_assigned = frappe.db.get_value(
			"Room", res.room,
			["name", "room_number", "housekeeping_status"], as_dict=True)

	# a whole villa with no Room of its own takes the property's member
	# rooms at check-in, so the desk checks it in as one unit. A villa type
	# with its own rooms gets the normal picker (one unit per stay).
	from kamra.kamra.doctype.reservation.reservation import (
		entire_place_rooms, uses_member_rooms)
	entire_place = None
	if not res.room and uses_member_rooms(res.property, res.room_type):
		entire_place = {"rooms": [
			r.room_number or r.name
			for r in entire_place_rooms(res.property, res.room_type)]}

	suggestion = None
	rooms = []
	if not res.room and not entire_place and res.status == "Confirmed":
		rooms = [
			{"name": r["name"], "room_number": r["room_number"],
			 "housekeeping_status": r["housekeeping_status"]}
			for r in free_rooms(res.property, res.room_type,
			                         res.check_in_date, res.check_out_date,
			                         group_booking=res.group_booking,
			                         ready_now=1)]
		from kamra.allocation import suggest_allocation
		for p_ in suggest_allocation(
				res.property, str(res.check_in_date))["proposals"]:
			if p_["reservation"] == res.name:
				suggestion = {
					"room": p_["suggested_room"],
					"room_number": p_["room_number"],
					"why": p_["why"],
					"needs_review": p_["needs_review"],
				}
				break

	return {
		"reservation": {
			"name": res.name, "status": res.status,
			"guest": res.guest, "guest_name": res.guest_name,
			"room_type": res.room_type,
			"room_type_name": frappe.db.get_value(
				"Room Type", res.room_type, "room_type_name"),
			"check_in_date": str(res.check_in_date),
			"check_out_date": str(res.check_out_date),
			"adults": res.adults, "children": res.children,
			"planned_check_in_time": str(res.get("planned_check_in_time") or ""),
			"vip": frappe.db.get_value("Guest", res.guest, "vip")
			       if res.guest else 0,
		},
		"readiness": {
			"phone": bool(guest and guest.get("phone")),
			"email": bool(guest and guest.get("email")),
			"id_on_file": bool(guest and guest.get("id_file")),
			"address_on_file": bool(guest and guest.get("address_proof_file")),
			"precheckin_status": res.get("precheckin_status") or "Not sent",
			"link_sent": bool(res.get("precheckin_link_sent")),
		},
		"room_assigned": room_assigned,
		"entire_place": entire_place,
		"suggestion": suggestion,
		"rooms": rooms,
	}


@frappe.whitelist()
@require_perm("Reservation", "check_in_out")
@retry_lost_race(turn=stay_property)
def check_in(reservation: str, room: str | None = None,
             invoice_currency: str | None = None,
             early_arrival: int = 0, confirm_price: int = 0):
	"""Check the guest in: the last step of the guided check-in.

	Hard gate: a room must be assigned (or passed here). Soft-required
	steps (ID, deposit, registration card, …) may still be open — the desk
	is warned and finishes them later. kamra.checkin.check_in_readiness
	lists hard blockers and pending backfill. Records who checked the guest
	in and when; a connected door-lock system then makes the keys recorded
	in the Keys step. `invoice_currency`: the desk's pick where the country
	pack offers one (kamra.localization.invoice_currency).

	A stay booked to arrive after today is refused (EarlyArrival) unless
	early_arrival=1: the arrival then moves to today, the nights it was
	booked for keep their booked rate and the extra nights take today's
	price. A stay with a voucher, an Amount or Absolute rate plan, or a
	holiday package is re-quoted for all nights. Call amend_stay_preview
	with early_arrival=1 first and pass confirm_price=1 when the total
	changes. A fixed price stay (an OTA total, a hand-set amount) keeps that
	price and adds the extra nights at today's price. One with no nightly
	rates of its own, or a day-use stay, cannot arrive early here."""
	doc = frappe.get_doc("Reservation", reservation)
	from kamra.checkin import after_check_in, assert_ready, early_arrival_to, evaluate, soft_pending
	moved_from, was_total = None, flt(doc.amount_after_tax)
	if doc.status == "Confirmed":
		target = early_arrival_to(doc)
		if target:
			if not cint(early_arrival):
				frappe.throw(_("{0} is booked to arrive on {1}. Checking in now moves the "
				               "arrival to {2} and bills the extra night(s).").format(
				             doc.guest_name, formatdate(doc.check_in_date), formatdate(target)),
				             exc=EarlyArrival, title=_("Early arrival"))
			moved_from = str(doc.check_in_date)
			# moves check_in_date on the doc and re-quotes; the save below writes it
			preview = _early_arrival_preview(doc)
			if not preview["reprices"]:
				frappe.throw(_("This booking has a fixed price, so the extra night(s) "
				               "can't be priced here. Book them as a separate stay, or "
				               "have the price changed first."))
			_require_price_confirmation(preview, confirm_price, doc.property)
		assert_ready(doc, room=room)
	if invoice_currency:
		from kamra.localization import pack_for, set_invoice_currency
		set_invoice_currency(pack_for(doc.property), doc, invoice_currency)
	if room:
		doc.room = room
	doc.status = "Checked In"
	doc.save(ignore_permissions=True)
	# HR-380 R5: a stay the platform collected comes in paid - its OTA Prepaid
	# line, in this transaction (a folio saying the guest owes the room is worse
	# than a failed check-in), with no till and on the check-in's permission
	from kamra.channel_payments import post_platform_payment
	post_platform_payment(doc)
	from kamra.savings import log_action
	if doc.room:
		where = frappe.db.get_value("Room", doc.room, "room_number") or doc.room
	else:
		where = "the whole villa"
	log_action("check_in", "Reservation", doc.name, doc.property,
	           rationale=f"{doc.guest_name} into {where}")
	if moved_from:
		log_action("early_arrival", "Reservation", doc.name, doc.property,
		           rationale=f"arrival {moved_from} -> {doc.check_in_date}")
	from kamra.payments import annul_outdated_links
	out = {"ok": True, "reservation": doc.name, "room": doc.room,
	       "checked_in_by": frappe.session.user,
	       # an earlier arrival or the guest's document may have changed the total
	       "link_notice": annul_outdated_links(doc, was_total)["notice"]}
	steps, _ctx = evaluate(doc)
	pending = soft_pending(steps)
	if pending:
		out["pending_backfill"] = [
			{"step": s["step_key"], "title": s["title"]} for s in pending]
	keys = after_check_in(doc)
	if keys:
		out["keys"] = keys
	return out


@frappe.whitelist(methods=["POST"])
@require_perm("Reservation", "handle_stays")
@retry_lost_race(turn=asked_property)
def walk_in(property: str, room_type: str, room: str, check_out_date: str,
            guest_name: str, phone: str | None = None,
            guest: str | None = None, adults: int = 2, children: int = 0,
            meal_plan: str | None = None, voucher_code: str | None = None,
            company: str | None = None, id_type: str | None = None,
            rate_plan: str | None = None,
            id_number: str | None = None, nationality: str | None = None,
            payment_mode: str | None = None, payment_amount: float = 0,
            payment_reference: str | None = None, pin: str | None = None,
            idempotency_key: str | None = None,
            payment_card_network: str | None = None,
            payment_card_last4: str | None = None,
            check_in_time: str | None = None,
            check_out_time: str | None = None,
            blacklist_override_reason: str | None = None,
            credit_override_reason: str | None = None,
            defer_check_in: int = 0,
            booked_via: str | None = None,
            ota_ref: str | None = None,
            ota_total: float = 0,
            ota_commission_pct: float | None = None,
            night_prices=None,
            over_capacity_reason: str | None = None,
            over_capacity_guests: int = 0,
            over_capacity_charge: float = 0,
            pets: int = 0,
            levy_exempt: int = 0,
            email: str | None = None,
            tax_resident: str | None = None,
            short_stay: int = 0, expected_total: float | None = None):
	"""Walk-in in one step: book, register the ID, check into the chosen
	room and take the money - the counter flow that used to be four screens.

	defer_check_in=1 books, assigns the room and takes the money (as an
	advance) but leaves the stay Confirmed, so the desk finishes it in the
	guided check-in. Without it, check_in runs now (room is enough; other
	soft-required steps stay as backfill). The walk-in records the steps it
	does itself (room, who pays, the ID when given).

	It is the same writers chained (create_booking → check_in →
	add_folio_payment), inside one request, so it is all-or-nothing: a
	refused PIN or a room that just sold rolls the booking back too.
	Arrival is always today (calendar, like every new booking - a lagging
	night audit must not turn walk-ins away); a future stay is a normal
	booking, not a walk-in.

	An OTA guest who books and arrives the same day is a walk-in booked
	via that site: booked_via / ota_ref / ota_total / ota_commission_pct
	work as in create_booking (the stay's source is then OTA). night_prices
	books nights at the desk's own prices, as in create_booking, and so do
	the extra guests by arrangement (over_capacity_*), pets and an exempt
	stay (levy_exempt): the stay saved is the one the desk was quoted. email
	goes on the guest's profile and tax_resident prices the nights, as in
	create_booking; short_stay books below the minimum of nights, as there. A
	bigger room costs a small party its full price only while a smaller one can
	be given right now (pricing.arriving_now, D-HR-232). expected_total: the total
	the desk was shown; at another one nothing is booked nor collected, as in
	create_booking."""
	from kamra.crs import assert_property_access
	from kamra.localization import pack_for, payment_modes, validate_id_type
	assert_property_access(property)

	amount = float(payment_amount or 0)
	if amount < 0:
		frappe.throw(_("Payment amount cannot be negative."))
	modes = payment_modes(pack_for(property))
	if amount and payment_mode not in modes:
		frappe.throw(_("Pick a payment mode: {0}.").format(", ".join(modes)))
	validate_id_type(property, id_type)

	from kamra.business_date import hotel_today
	check_in_date = hotel_today(property, nowdate())
	# a same-day check-out is a day-use walk-in (hourly), never the past
	if str(check_out_date) < check_in_date:
		frappe.throw(_("Check-out must be today (day use) or later ({0}).")
		             .format(formatdate(check_in_date, "dd/MM/yyyy")))

	r = frappe.db.get_value("Room", room, ["property", "room_type"],
	                        as_dict=True)
	if not r or r.property != property or r.room_type != room_type:
		from kamra.notifications import room_no, room_type_name
		frappe.throw(_("Room {0} is not a {1} room here.").format(
			room_no(room), room_type_name(room_type)))

	# Money guards first, so a locked till refuses before anything is booked
	# rather than after the guest already holds a key.
	if amount:
		from kamra.authz import require_cashier_pin
		from kamra.cashier import require_open_session
		require_cashier_pin(property, pin)
		require_open_session(property)

	from kamra.pricing import arriving_now
	with arriving_now(property, check_in_date):
		booked = create_booking(
			property=property, room_type=room_type,
			check_in_date=check_in_date, check_out_date=check_out_date,
			guest_name=guest_name, phone=phone, guest=guest,
			adults=adults, children=children, meal_plan=meal_plan,
			rate_plan=rate_plan,
			voucher_code=voucher_code, company=company,
			booking_type="Corporate" if company else "Individual",
			source="Walk-in", room=room, assign_room=0,
			idempotency_key=idempotency_key,
			check_in_time=check_in_time, check_out_time=check_out_time,
			blacklist_override_reason=blacklist_override_reason,
			credit_override_reason=credit_override_reason,
			booked_via=booked_via, ota_ref=ota_ref, ota_total=ota_total,
			ota_commission_pct=ota_commission_pct, night_prices=night_prices,
			over_capacity_reason=over_capacity_reason,
			over_capacity_guests=over_capacity_guests,
			over_capacity_charge=over_capacity_charge, pets=pets,
			levy_exempt=levy_exempt, email=email, tax_resident=tax_resident,
			short_stay=short_stay, expected_total=expected_total)
	reservation = booked["reservation"]
	folio_filter = {"reservation": reservation, "folio_type": "Guest"}

	if booked.get("idempotent_replay"):
		# a double-tap on the button: report what the first tap did, its money too. Another payment is
		# refused: never answer "already there" for money nobody recorded
		was = frappe.db.sql(
			"""SELECT fp.amount, fp.mode FROM `tabFolio Payment` fp JOIN `tabFolio` f ON f.name = fp.parent
			   WHERE fp.parenttype = 'Folio' AND f.reservation = %s AND fp.idempotency_key = %s LIMIT 1""",
			(reservation, (idempotency_key or "").strip()), as_dict=True)
		taken = flt(was[0].amount) if was else 0
		if abs(taken - amount) > 0.009 or (was and was[0].mode != payment_mode):
			from kamra.localization import money_text
			frappe.throw(_("This arrival was already booked before the connection dropped ({0}). Collected: {1}. "
			               "Record any other payment on that booking's bill.").format(
				reservation, money_text(property, taken) + (f" ({_(was[0].mode)})" if was else "")))
		return {
			"reservation": reservation, "room": booked["room"],
			"room_number": frappe.db.get_value(
				"Room", booked["room"], "room_number"),
			"folio": frappe.db.get_value("Folio", folio_filter),
			**({} if booked["status"] == "Checked In" else {"checked_in": 0}),
			"amount_after_tax": booked.get("amount_after_tax"),
			"paid": taken,
			"idempotent_replay": 1,
		}

	id_fields = {k: v for k, v in (("id_type", id_type),
	                               ("id_number", (id_number or "").strip()),
	                               ("nationality", nationality)) if v}
	res_doc = frappe.get_doc("Reservation", reservation)
	if id_fields:
		from kamra.guest_documents import own_profile
		frappe.db.set_value("Guest", own_profile(res_doc, id_fields), id_fields)

	# what the walk-in counter did itself, recorded under this operator
	from kamra.checkin import record_step
	record_step(res_doc, "billing_check", "done", note="Walk-in",
	            payer="Company" if company else "Guest")
	if id_fields.get("id_number"):
		record_step(res_doc, "guest_ids", "done", note="Walk-in ID")

	if cint(defer_check_in):
		folio = None
		if amount:
			folio = record_advance(reservation, amount, mode=payment_mode,
			                       reference=payment_reference, pin=pin,
			                       idempotency_key=idempotency_key, card_network=payment_card_network,
			                       card_last4=payment_card_last4)["folio"]
		return {
			"reservation": reservation, "room": room,
			"room_number": frappe.db.get_value("Room", room, "room_number"),
			"folio": folio or frappe.db.get_value("Folio", folio_filter),
			"checked_in": 0,
			"amount_after_tax": booked.get("amount_after_tax"),
			"paid": amount,
			**({"credit_warning": booked["credit_warning"]}
			   if booked.get("credit_warning") else {}),
		}

	if amount:
		# as record_advance above: never again what the platform already collects (HR-496)
		from kamra.channel_payments import refuse_platform_money
		refuse_platform_money(reservation, amount)
	check_in(reservation, room)
	folio = frappe.db.get_value("Folio", folio_filter)

	if amount:
		add_folio_payment(folio, payment_mode, amount,
		                  reference=payment_reference, pin=pin,
		                  kind="Advance", card_network=payment_card_network,
		                  card_last4=payment_card_last4, idempotency_key=idempotency_key)

	return {
		"reservation": reservation,
		"room": room,
		"room_number": frappe.db.get_value("Room", room, "room_number"),
		"folio": folio,
		"amount_after_tax": booked.get("amount_after_tax"),
		"paid": amount,
		**({"credit_warning": booked["credit_warning"]}
		   if booked.get("credit_warning") else {}),
	}


@frappe.whitelist(methods=["POST"])
@require_perm("Reservation", "handle_stays")
def upload_occupant_id(reservation: str, row: str, image: str, kind: str = "id"):
	"""ID document (kind "id") or face photo (kind "photo") for one
	occupant on the stay register. Same security pipeline as every ID
	image: decoded, re-encoded through PIL (the sanitisation boundary),
	stored private, attached to the reservation so checkout retention
	rules find it. Checkout discards the ID, never the photo."""
	from kamra.id_documents import _decode, _sanitise

	if kind not in ("id", "photo"):
		frappe.throw(_("kind must be 'id' or 'photo'."))
	res = frappe.get_doc("Reservation", reservation)
	match = [o for o in (res.get("occupants") or []) if o.name == row]
	if not match:
		frappe.throw(_("No such occupant row on this stay."))
	occ = match[0]
	from kamra.localization import adult_age, is_minor, minor_id_kept, pack_for
	pack = pack_for(res.property)
	if is_minor(pack, occ.age or None) and not minor_id_kept(pack, occ.nationality):
		frappe.throw(_("Registration law needs only the name and age of a guest under {0}; their ID and photo "
		               "are not kept.").format(adult_age(pack)))
	if kind == "photo":
		content = _sanitise(_decode(image))
		old_photo = occ.get("photo")
		fdoc = frappe.get_doc({
			"doctype": "File",
			"file_name": f"occupant-photo-{res.name}-{occ.idx}.jpg",
			"attached_to_doctype": "Reservation",
			"attached_to_name": res.name,
			"is_private": 1,
			"content": content,
		}).insert(ignore_permissions=True)
		frappe.db.set_value("Stay Occupant", occ.name, "photo", fdoc.file_url,
		                    update_modified=False)
		if old_photo:  # only once the new one is safely stored
			from kamra.privacy import _delete_files
			_delete_files("Reservation", res.name, url=old_photo)
		from kamra.savings import log_action
		log_action("occupant_photo_capture", "Reservation", res.name, res.property,
		           rationale=f"Photo taken for occupant {occ.full_name}")
		return {"ok": True, "file": fdoc.file_url, "row": occ.name}
	content = _sanitise(_decode(image))
	old = occ.get("id_file")
	fdoc = frappe.get_doc({
		"doctype": "File",
		"file_name": f"occupant-id-{res.name}-{occ.idx}.jpg",
		"attached_to_doctype": "Reservation",
		"attached_to_name": res.name,
		"is_private": 1,
		"content": content,
	}).insert(ignore_permissions=True)
	frappe.db.set_value("Stay Occupant", occ.name, "id_file", fdoc.file_url,
	                    update_modified=False)
	if old:  # the one it replaces goes, only once the new one is safely stored: no screen shows it any more
		from kamra.id_documents import DOC_FIELD, remove_picture
		occ.id_file = fdoc.file_url
		remove_picture("Reservation", res.name, None, old, [(DOC_FIELD, res.get(DOC_FIELD)), *(
			(None, url) for o in res.occupants for url in (o.get("id_file"), o.get("photo")))])
	from kamra.savings import log_action
	log_action("occupant_id_capture", "Reservation", res.name, res.property,
	           rationale=f"ID captured for occupant {occ.full_name}")
	return {"ok": True, "file": fdoc.file_url, "row": occ.name}


@frappe.whitelist(methods=["POST"])
@require_perm("Guest", "handle_guests", scope={"guest": "Guest"})
def upload_guest_document(guest: str, kind: str, image: str, reservation: str | None = None):
	"""The desk captures or replaces a guest's document while preparing
	the GRC - walk-ins, or a newer copy over last visit's. kind is 'id'
	or 'address'; stored privately, one current copy per slot. `reservation`,
	whose card it is: an ID goes on it when another stay shares the profile."""
	if kind not in ("id", "address"):
		frappe.throw(_("kind must be 'id' or 'address'."))
	if not frappe.db.exists("Guest", guest):
		frappe.throw(_("Guest not found."))
	if kind == "id" and reservation:
		from kamra.guest_documents import keep_shared_picture
		if url := keep_shared_picture(guest, reservation, image):
			return {"ok": True, "file": url, "reservation": reservation}
	field = "id_file" if kind == "id" else "address_proof_file"
	from kamra.public_api import _save_id_image
	url = _save_id_image(guest, image, field)
	frappe.db.set_value("Guest", guest, field, url, update_modified=False)
	if kind == "id":
		from kamra.localization import guest_document_changed
		guest_document_changed(guest=guest)
	return {"ok": True, "file": url}


def _mask_id(value: str | None) -> str | None:
	"""'987654321012' → '••••••••1012' - enough for the register audit
	trail without holding the full number."""
	if not value or len(value) <= 4 or value.startswith("•"):
		return value
	return "•" * (len(value) - 4) + value[-4:]


def _scrub_stay_ids(res):
	"""Verify & Discard retention: after checkout, keep only the last 4
	digits of every ID collected for the stay - and the ID scan itself leaves
	with the guest.

	The scan has to go with the number. Masking the digits while a full
	photograph of the same Aadhaar sits on disk would make the whole setting
	a lie."""
	if frappe.db.get_value("Property", res.property, "id_retention") \
			!= "Verify & Discard":
		return
	for o in res.get("occupants") or []:
		if o.id_number:
			frappe.db.set_value("Stay Occupant", o.name, "id_number",
			                    _mask_id(o.id_number), update_modified=False)
		if o.get("id_file"):
			# occupant scans leave with the party, like every other ID
			for f in frappe.get_all("File", filters={
					"attached_to_doctype": "Reservation",
					"attached_to_name": res.name,
					"file_url": o.id_file}, pluck="name"):
				frappe.delete_doc("File", f, force=True,
				                  ignore_permissions=True)
			frappe.db.set_value("Stay Occupant", o.name, "id_file", None,
			                    update_modified=False)
	guest_row = frappe.db.get_value("Guest", res.guest,
	                                ["id_number", "visa_number"], as_dict=True) or {}
	if guest_row.get("id_number"):
		frappe.db.set_value("Guest", res.guest, "id_number",
		                    _mask_id(guest_row.id_number), update_modified=False)
	# a visa number is passport-grade PII: same last-four mask as the ID
	if guest_row.get("visa_number"):
		frappe.db.set_value("Guest", res.guest, "visa_number",
		                    _mask_id(guest_row.visa_number), update_modified=False)
	from kamra.id_documents import discard_id_document
	discard_id_document(res.name)  # logs and moves on; never breaks checkout
	# the document photos are part of the same promise: verified, discarded
	# (visa_file too — a photo attached on the Guest form must leave as well)
	for field in ("id_file", "address_proof_file", "visa_file"):
		if frappe.db.get_value("Guest", res.guest, field):
			for f in frappe.get_all("File", filters={
					"attached_to_doctype": "Guest",
					"attached_to_name": res.guest,
					"attached_to_field": field}, pluck="name"):
				frappe.delete_doc("File", f, force=True,
				                  ignore_permissions=True)
			frappe.db.set_value("Guest", res.guest, field, None,
			                    update_modified=False)


def cancellation_tier_for(property: str, days_before: int) -> dict | None:
	"""The tier covering a cancellation this many days before arrival.

	Tiers are bands keyed by the days remaining: 7/0%, 3/50%, 0/100% reads
	as free beyond a week, half between three and seven days, nothing back
	inside three. The band with the highest `days_before` at or below the
	days remaining wins. A property with no tiers keeps the single-window
	policy, so nothing changes for anyone who has not set them up.
	"""
	from kamra.sold_terms import tiers_of
	return _tier_at(tiers_of(property), days_before)


def _tier_at(tiers: list[dict], days_before: int) -> dict | None:
	"""cancellation_tier_for on a list of tiers (sold_terms.tiers_of): the
	property's, or the ones a booking was sold on."""
	for t in tiers:
		if int(days_before) >= t["days_before"]:
			return dict(t)
	# earlier than every band (a late cancellation on a policy whose lowest
	# band is above zero): the strictest one applies
	return dict(tiers[-1]) if tiers else None


def _cancellation_terms(res):
	"""Policy + fee estimate for a reservation, before anyone commits: what the
	guest would pay, tax included, by the terms it was sold on (kamra.sold_terms)."""
	from frappe.utils import date_diff

	from kamra import sold_terms
	from kamra.folio import fee_total

	sold = sold_terms.of(res)
	days_before = date_diff(res.check_in_date, nowdate())
	free_days = sold["free_cancel_days"]

	if sold["non_refundable"]:
		# Peak dates are sold on the understanding that they are not given
		# back; no band of the policy applies. So is the non-refundable rate
		# (kamra.non_refundable), whatever its dates.
		plan = sold.get("rate_plan")
		label = ((frappe.db.get_value("Rate Plan", plan, "rate_plan_name") or plan) if plan
		         else sold["season"] or "Non-refundable dates")
		return {
			"days_before_arrival": days_before,
			"free_cancel_days": free_days,
			"inside_window": True,
			"fee_basis": "100% of stay",
			"tier": {"days_before": days_before, "charge_pct": 100.0, "label": label},
			"non_refundable": True,
			"non_refundable_season": sold["season"],
			"non_refundable_rate": bool(plan),
			"estimated_fee": fee_total(res, "", pct=100),
		}

	tier = _tier_at(sold["tiers"], days_before)
	if tier:
		pct = tier["charge_pct"]
		return {
			"days_before_arrival": days_before,
			"free_cancel_days": free_days,
			"inside_window": pct > 0,
			"fee_basis": f"{pct:g}% of stay",
			"tier": tier,
			"estimated_fee": fee_total(res, "", pct=pct),
		}

	inside_window = sold_terms.inside_window(sold, days_before)
	basis = sold["cancellation_fee"]
	return {
		"days_before_arrival": days_before,
		"free_cancel_days": free_days,
		"inside_window": inside_window,
		"fee_basis": basis,
		"tier": None,
		"estimated_fee": fee_total(res, basis) if inside_window else 0.0,
	}


@frappe.whitelist()
@require_perm("Reservation", "handle_stays")
def cancellation_preview(reservation: str):
	"""What cancelling right now would cost, tax included - shown before
	confirming - and whether the user may waive it (authz.can_waive_fee). A
	booking still waiting for its payment (UNSECURED_STATUSES) or on the waitlist
	cancels free (CANCELS_FREE)."""
	from frappe.utils import date_diff

	from kamra.authz import can_waive_fee
	res = frappe.get_doc("Reservation", reservation)
	if res.status in CANCELS_FREE:
		return {"days_before_arrival": date_diff(res.check_in_date, nowdate()),
		        "free_cancel_days": 0, "inside_window": False,
		        "fee_basis": "None", "estimated_fee": 0.0, "unsecured": True,
		        "can_waive": can_waive_fee()}
	return {**_cancellation_terms(res), "unsecured": False,
	        "can_waive": can_waive_fee()}


# cancelled with no policy fee: a booking still waiting for its payment, or one on
# the waitlist, which never held a room nor took money (HR-479)
CANCELS_FREE = (*UNSECURED_STATUSES, "Waitlist")

CANCEL_REASONS = ["Guest request", "Change of plans", "Duplicate booking",
                  "Payment failed", "Weather / travel disruption",
                  "Booked elsewhere", "Other"]


def _do_cancel(res, reason: str = "Guest request", note: str | None = None,
               waive_fee: int = 0, issue_credit_note: int = 0,
               no_fee: bool = False, inside_window: bool | None = None,
               channel_fee: float | None = None, refuse_paid: bool = True) -> dict:
	"""Shared cancel path for desk API and OTA channel manager. no_fee: the
	booking was never secured, so no policy fee applies (not a waiver).
	inside_window: None keeps the hotel's own window (_cancellation_terms);
	True / False replaces it - a channel booking the hotel collects follows
	the channel's free cancellation (HR-380). The fee basis and tier still
	come from _cancellation_terms. channel_fee: what the channel says it
	charges, tax included, stands instead of all of it (0 when the hotel waived
	it there), up to the booking's total. The booking's open payment links are
	annulled with it; one the guest already paid refuses the cancellation, unless
	refuse_paid is off (a platform's cancel stands: the desk is told)."""
	from frappe.model.naming import make_autoname

	if reason not in CANCEL_REASONS:
		reason = "Other"
	terms = _cancellation_terms(res)
	if channel_fee is not None:
		total = flt(res.amount_after_tax)
		pct = min(100.0, 100 * channel_fee / total) if total > 0 else 0.0
		inside_window = pct > 0
		terms.update(fee_basis=f"{pct:.4g}% of stay", tier={"charge_pct": pct})

	summary = (f"Cancel {res.name} · {reason}"
	           + (" · fee waived" if int(waive_fee or 0) else ""))

	window = terms["inside_window"] if inside_window is None else bool(inside_window)
	fee = 0.0
	if window and not int(waive_fee or 0) and not no_fee \
			and terms["fee_basis"] != "None":
		from kamra.folio import CANCELLATION_FEE, fee_label, fee_total, post_policy_fee
		pct = terms["tier"]["charge_pct"] if terms.get("tier") else None
		# with its tax, as cancellation_preview said: what is left of a payment
		# (a refund, a credit note) is what the folio leaves
		if post_policy_fee(res, terms["fee_basis"],
		                   fee_label(res.property, CANCELLATION_FEE, terms["fee_basis"]), pct=pct):
			fee = fee_total(res, terms["fee_basis"], pct=pct)

	res.status = "Cancelled"
	res.cancellation_reason = reason
	res.cancellation_note = note or ""
	res.cancellation_number = make_autoname("CXL-.YYYY.-.#####")
	res.cancellation_fee = fee
	if channel_fee is not None and fee and res.get("ota_sent"):
		from kamra.channel_manager import sent_by_platform
		from kamra.channel_payments import FEE_SENT
		res.ota_sent = json.dumps({**sent_by_platform(res), FEE_SENT: fee}, sort_keys=True)
	res.cancelled_on = frappe.utils.now_datetime()
	frappe.flags.kamra_cancelling = True
	try:
		# ignore_permissions: both callers are pre-authorized — the desk wrapper
		# via @require_roles, the OTA webhook worker as a trusted internal caller
		# (it runs as Guest). Validation (villa lockout etc.) still runs.
		res.save(ignore_permissions=True)
	finally:
		frappe.flags.kamra_cancelling = False
	from kamra.channel_payments import follow_card
	follow_card(res.name)  # a fee the platform's card had already paid

	voucher_code = None
	if int(issue_credit_note or 0) == 1:
		# read again: a group's main room may just have paid the others' (kamra.group_money)
		paid = flt(frappe.db.get_value("Reservation", res.name, "advance_paid"))
		from kamra.group_deposit import money_on_bill
		if money_on_bill(res.get("group_booking")) > 0:
			# money on the group's bill is given back from there (group_money): only
			# what was paid on its own folio
			own = _guest_folio_sums([res.name]).get(res.name)
			paid = min(paid, float(own.paid) if own else 0.0)
		credit_amount = max(0.0, paid - fee)
		if credit_amount > 0:
			import random
			import string
			code_suffix = ''.join(random.choices(string.ascii_uppercase + string.digits, k=6))
			voucher_code = f"CN-{res.name.split('-')[-1]}-{code_suffix}"

			from frappe.utils import add_days, today
			voucher = frappe.get_doc({
				"doctype": "Discount Voucher",
				"property": res.property,
				"voucher_code": voucher_code,
				"discount_type": "Amount",
				"value": credit_amount,
				"valid_from": today(),
				"valid_to": add_days(today(), 180),
				"max_uses": 1,
				"disabled": 0
			})
			voucher.insert(ignore_permissions=True)

	from kamra.payments import annul_links_of_cancelled
	annul_links_of_cancelled(res, refuse_paid=refuse_paid)  # last: the gateway cannot be rolled back

	from kamra.savings import log_action
	log_action("cancel_reservation", "Reservation", res.name, res.property,
	           minutes_saved=8, rationale=summary)

	out = {"reservation": res.name,
	       "cancellation_number": res.cancellation_number,
	       "fee": fee, "waived": bool(int(waive_fee or 0)),
	       "credit_note_voucher": voucher_code}
	if res.flags.group_bill_left:  # the last room of a group, its bill not settled
		out["warning"] = res.flags.group_bill_left
	return out


@frappe.whitelist()
@require_perm("Reservation", "handle_stays")
@retry_lost_race(turn=stay_property)
def cancel_reservation(reservation: str, reason: str = "Guest request",
                       note: str | None = None, waive_fee: int = 0,
                       agent: str | None = None, issue_credit_note: int = 0):
	"""Cancel a booking, applying the cancellation policy it was sold on:
	free outside the window, else the configured fee lands on the folio.
	Issues a cancellation number the guest can hold on to. Pass
	waive_fee=1 to cancel graciously (logged) - the manager's call only
	(authz.require_fee_waiver). A booking still waiting for its payment
	(Pending Payment / Held), or on the waitlist, cancels with no fee.

	The cancellation is recorded in the action log.
	"""
	from kamra.authz import require_fee_waiver
	require_fee_waiver(waive_fee)
	res = frappe.get_doc("Reservation", reservation)
	if res.status in CANCELS_FREE:
		return _do_cancel(res, reason=reason, note=note, no_fee=True)
	if res.status != "Confirmed":
		frappe.throw(_("Only confirmed bookings can be cancelled - "
		               "checked-in stays check out."))
	return _do_cancel(res, reason=reason, note=note, waive_fee=waive_fee,
	                  issue_credit_note=issue_credit_note)


@frappe.whitelist()
@require_perm("Reservation", "handle_stays")
def cancellation_letter(reservation: str):
	"""Everything the printable cancellation confirmation needs, and the language to
	print it in. While a card payment of the booking is asked whose it was (`ask`,
	channel_payments.card_asks), it gives no figure of what the guest paid or gets back."""
	res = frappe.get_doc("Reservation", reservation)
	if res.status != "Cancelled":
		frappe.throw(_("This reservation is not cancelled."))
	prop = frappe.get_doc("Property", res.property)
	guest = frappe.get_doc("Guest", res.guest)
	from kamra.channel_payments import card_asks, guests_advance, outside_asks
	from kamra.guest_contact import _language
	# a card payment asked whose it was (D-HR-169): no figure of the guest's until it is answered, on the booking
	ask = bool(card_asks(res) or outside_asks(res))
	mine = {"paid": None, "back": None} if ask else guests_advance(res)
	return {
		"language": _language(res, prop.get("booking_language")),  # the guest's, as the mail
		"property": {
			"property_name": prop.property_name,
			"logo_url": prop.get("logo_url"),
			"address": ", ".join(filter(None, [  # nosemgrep: frappe-no-functional-code -- filter(None, ...) drops empty address parts; equivalent to a comprehension
				prop.address_line, prop.city, prop.state, prop.pincode])),
			"phone": prop.phone, "email": prop.email,
		},
		"guest": {"full_name": guest.full_name, "phone": guest.phone,
		          "email": guest.email},
		"reservation": {
			"name": res.name,
			"room_type": (res.room_type or "").split("-")[-1],
			"check_in_date": str(res.check_in_date),
			"check_out_date": str(res.check_out_date),
			"nights": res.nights,
			"amount_after_tax": float(res.amount_after_tax or 0),
			"cancellation_number": res.cancellation_number,
			"cancellation_reason": res.cancellation_reason,
			"cancellation_fee": float(res.cancellation_fee or 0),
			"cancelled_on": str(res.cancelled_on or ""),
			"advance_paid": mine["paid"],
			"refund_due": mine["back"],
		},
		"ask": ask,
	}


def _assert_settled(doc, credit_override_reason: str | None = None) -> list[dict]:
	"""A guest never departs owing money, or owed it (issue #132).

	Every night is posted first, because night audit may not have run for the
	last one. Only what the company pays moves to the city ledger: the stay's
	Company folio, or the group master when the group's company has credit.
	The guest's own folios (Guest, Extra) - liquor, extras, anything the
	billing rules left on the guest - are the guest's to settle, so a balance
	there refuses the check-out. Closed folios count too: a bill closed with
	money still on it is still owed. frappe.flags.allow_unsettled_checkout is
	for seed and test scripts only - no endpoint sets it.

	Before anything moves, the property's credit control (kamra.credit)
	checks each company once for everything the stay bills to it. Returns
	the checks that warned or were overridden, for the desk to show.
	"""
	if frappe.flags.allow_unsettled_checkout:
		return []
	from kamra.checkout import settlement_position, with_back_now
	from kamra.folio import post_remaining_nights
	from kamra.group_money import main_leaves
	from kamra.localization import money_text

	post_remaining_nights(doc)
	main_leaves(doc)
	# the one judgement of what is owed either way, shared with the desk's
	# check-out sheet (checkout_context)
	position = settlement_position(doc.name)
	owed, refund = position["owed"], position["refund_due"]
	to_city_ledger = [(f, c) for f, c, _b in position["to_city_ledger"]]
	from kamra.channel_payments import back_now, card_declined, card_due
	refund = with_back_now(position, back_now(doc.name))  # what the card owes on the bill hides it
	if owed and card_declined(doc):
		# the platform's virtual card did not go through (HR-557b, D-HR-171): its part stays on the bill, to be claimed
		# from the platform - never the guest's; what they owe of their own is still owed
		owed = max(0.0, round(flt(owed) - card_due(doc.name), 2))
	if owed:
		frappe.throw(_("Cannot check out: {0} is still owed. Collect payment "
		               "or transfer it to the city ledger before departure.").format(money_text(doc.property, owed)),
		             title=_("Settle before check-out"))
	if refund:
		frappe.throw(_("Cannot check out: the guest is owed {0}. Issue the "
		               "refund before departure.").format(money_text(doc.property, refund)),
		             title=_("Settle before check-out"))
	# nothing moves until the guest's side is settled - and the company's
	# credit is checked once for everything the stay bills to it
	from kamra.credit import enforce_company_credit
	by_company: dict[str, list[str]] = {}
	for folio, company in to_city_ledger:
		by_company.setdefault(company, []).append(folio)
	credit = []
	for company, folios in by_company.items():
		amount = sum(float(frappe.db.get_value("Folio", f, "balance") or 0)
		             for f in folios)
		res = enforce_company_credit(
			company, doc.property, amount,
			override_reason=credit_override_reason,
			context="check-out", reference_doctype="Reservation",
			reference_name=doc.name, exclude_folios=folios)
		if not res["ok"]:
			credit.append(res)
	from kamra.ledger import transfer_to_city_ledger
	for folio, company in to_city_ledger:
		transfer_to_city_ledger(folio, company, credit_check=False)
	return credit



@frappe.whitelist()
@require_perm("Folio", "view_folio")
def checkout_context(reservation: str):
	"""Everything the guided check-out needs in one round trip, without
	changing anything: each folio with its lines and invoice, as it will
	stand once check-out posts the remaining nights (worked out inside a
	savepoint that is always rolled back), bills not on the folio yet (open
	restaurant orders, laundry), a late check-out, what the guest owes
	(`collect`) or is owed (`refunds`: a held security deposit first, through
	its own refund path), what moves to the city ledger and its credit
	check, whether a cashier PIN and an open till are needed, every refusal
	check-out would give (`blockers`, each tied to its step) and the
	property's check-out SOP. check_out judges the balances with the same
	helper (kamra.checkout.settlement_position), so the two never disagree.
	Safe to call again and again: opening the sheet writes nothing."""
	from kamra.checkout import checkout_context as _context
	from kamra.sop import _template_steps, evaluate_sop_steps, next_tip

	ctx = _context(reservation)
	prop = frappe.db.get_value("Reservation", reservation, "property")
	meta, steps = _template_steps(prop, "checkout")
	evaluated = evaluate_sop_steps("checkout", steps, ctx) if meta else []
	ctx["sop"] = {
		"name": meta.get("name") if meta else None,
		"key": "checkout",
		"title": (meta or {}).get("title") or "Checkout",
		"steps": evaluated,
		"next_tip": next_tip(evaluated),
	}
	return ctx


def _posted_since_check_in(reservation: str) -> bool:
	"""A charge or a payment came on the stay's bill after its check-in. What
	was there when the guest arrived (the advance, the voucher, an extra of the
	booking, the lines the check-in itself opened the bill with) belongs to the
	booking, as long as that folio is still open. Neither does a voided charge
	count, nor the OTA Prepaid lines of a booking the platform collected
	(check-in and modifications, on an open folio): reversing takes them off."""
	from kamra.channel_payments import _is_platform_key
	from kamra.folio import NOT_VOIDED
	from kamra.ledger import rows_posted_by
	folios = frappe.get_all("Folio", filters={"reservation": reservation},
	                        fields=["name", "status"])
	if not folios:
		return False
	names = tuple(f.name for f in folios)
	open_ = {f.name for f in folios if f.status == "Open"}
	# the check-in writes its log once the bill is open (Reservation.handle_check_in)
	since = (frappe.db.sql(
		"""SELECT MAX(creation) FROM `tabAgent Action Log`
		   WHERE action_type = 'check_in' AND reference_doctype = 'Reservation'
		     AND reference_name = %s""", reservation) or [[None]])[0][0]
	charges = frappe.db.sql(
		"SELECT fc.name, fc.parent FROM `tabFolio Charge` fc "
		"WHERE fc.parenttype = 'Folio' AND fc.parent IN %(folios)s AND " + NOT_VOIDED,
		{"folios": names}, as_dict=True)
	had = rows_posted_by(names, "Folio Charge", since)
	if any(c.parent not in open_ or c.name not in had for c in charges):
		return True
	# the key is checked in Python, not SQL: a NULL idempotency_key inside a
	# SQL NOT(...) would skip the row
	payments = frappe.get_all("Folio Payment", filters={"parent": ("in", names)},
	                          fields=["name", "parent", "idempotency_key"])
	had = rows_posted_by(names, "Folio Payment", since)
	return any(p.parent not in open_ or not (
		p.name in had or _is_platform_key(p.idempotency_key, reservation))
		for p in payments)


def _reverse_check_in_blocker(doc) -> str | None:
	"""Why this stay's check-in can't be reversed now, or None (OPERA's
	Reverse Check In: checked in today, nothing posted since). What the guest
	paid before arriving is no obstacle: it goes back to being an advance."""
	from kamra.business_date import get_business_date
	if doc.status != "Checked In":
		return _("Only a checked-in stay can have its check-in reversed.")
	at = doc.get("checked_in_at")
	# past midnight and before the audit, the check-in is dated a day ahead
	if not at or str(getdate(at)) < str(get_business_date(doc.property)):
		return _("The night audit has run since this check-in, so it can't be "
		         "reversed. Check the guest out instead.")
	if _posted_since_check_in(doc.name):
		return _("A charge or payment is on the bill: void it, or check the guest out.")
	# an authorization holds the deposit with no payment on the bill
	if frappe.db.exists("Security Deposit", {"reservation": doc.name,
	                                         "status": ("in", ("Collected", "Held"))}):
		return _("A security deposit is held for this stay: release or refund it "
		         "first, or check the guest out.")
	return None


# A booking that never became a stay, and holds nothing anyone owes or keeps,
# may be deleted for real (delete_reservation). Requested waits for an answer;
# Held and Pending Payment may be being paid right now - they cancel first.
DELETABLE_STATUSES = ("Cancelled", "Waitlist", "Inquiry", "Quoted")
# what hangs from a deletable booking, and what is done with it on delete
_DELETED_WITH_IT = ("Payment Link Record", "Assistant Change Request")
_UNLINKED = ("WhatsApp Message", "Channel Message Thread", "Assistant Conversation")
# the action log keeps the name of the booking, its bill and its tasks as text: the trail of what was done
_KEPT_AS_TRAIL = ("Agent Action Log",)


def _records_linking(doctype: str, name: str, *, fresh: bool) -> list[tuple[str, str]]:
	"""(doctype, name) of every record that names this one - its Link fields
	and Dynamic Links, as Frappe's own delete check finds them, the
	`ignore_links_on_delete` doctypes aside (comments, versions, files...).
	A child-table row counts as its parent. fresh asks every Dynamic Link
	field; otherwise only those Frappe's cached map says point at this doctype
	(the drawer, opened all the time)."""
	from frappe.model.delete_doc import get_linked_docs
	from frappe.model.dynamic_links import fetch_distinct_link_doctypes, get_dynamic_links
	ignored = set(frappe.get_hooks("ignore_links_on_delete"))
	found = [(r["reference_doctype"], r["reference_docname"])
	         for r in get_linked_docs(frappe._dict(doctype=doctype, name=name))]
	for df in get_dynamic_links():
		if df.parent in ignored:
			continue
		meta = frappe.get_meta(df.parent)
		if meta.issingle:
			continue
		try:
			if not fresh and doctype not in (fetch_distinct_link_doctypes(df.parent, df.options) or ()):
				continue
			rows = frappe.get_all(df.parent, filters={df.options: doctype, df.fieldname: name,
			                                          "docstatus": ("!=", 2)},
			                      fields=["name", "parent", "parenttype"] if meta.istable else ["name"],
			                      limit=20, order_by=None)
		except frappe.db.TableMissingError:
			continue
		found += [(r.parenttype, r.parent) if meta.istable else (df.parent, r.name) for r in rows]
	return found


def _linked_problem(doctype: str) -> str:
	return _("This booking has {0} linked to it: it cannot be deleted.").format(_(doctype))


def _open_tasks(reservation: str) -> list[str]:
	"""Its housekeeping tasks still to do: they go with the booking."""
	return frappe.get_all("Housekeeping Task", filters={
		"reservation": reservation, "status": ("not in", ("Done", "Verified"))}, pluck="name")


def _delete_keeping_trail(doctype: str, name: str) -> None:
	"""Delete a record that goes with its booking. Frappe's own check would let
	the action log hold it: the same check here, live, leaves only the log out,
	and whatever else names the record keeps it, said in the desk's words."""
	held = sorted({dt for dt, _dn in _records_linking(doctype, name, fresh=True)} - set(_KEPT_AS_TRAIL))
	if held:
		frappe.throw(_linked_problem(held[0]), frappe.ValidationError)
	frappe.delete_doc(doctype, name, ignore_permissions=True, force=True)
	_drop_bells(doctype, name)


def _drop_bells(doctype: str, name: str) -> None:
	"""The bell's lines about a record that is gone: they would open nothing."""
	frappe.db.delete("Kamra Notification", {"reference_doctype": doctype, "reference_name": name})


def _delete_problem(res, *, ask_gateway: bool, fresh: bool | None = None) -> str | None:
	"""Why this booking can't be deleted, or None. Nothing a guest paid, owes
	or was invoiced for, nothing a platform or a group holds, no live payment
	link: and anything else that names it, of a kind this rule does not know,
	keeps it too. ask_gateway also asks the gateway how its open links stand and
	whether a payment is still on its way (delete_reservation only: never from the
	drawer), and keeps the links' dates; fresh (by default, as ask_gateway) reads
	every Dynamic Link field live. An open link with no date may be long dead: the
	drawer lets it through when the gateway can be asked on delete."""
	fresh = ask_gateway if fresh is None else fresh
	from kamra import localization as loc
	from kamra.payments import RECORD, ask_open_links, gateway_tells, unsettled_payment
	if res.status not in DELETABLE_STATUSES:
		return _("Only cancelled, waitlisted or unconfirmed bookings can be deleted.")
	if res.get("ota_ref"):
		return _("This booking came from {0}: it cannot be deleted.").format(
			res.get("channel") or _("a platform"))
	folios = frappe.get_all("Folio", filters={"reservation": res.name}, pluck="name")
	names = _records_linking("Reservation", res.name, fresh=fresh)
	for folio in folios:
		names += _records_linking("Folio", folio, fresh=fresh)
	# and what names the links and tasks that would go with it
	going = {(RECORD, dn) for dt, dn in names if dt == RECORD}
	going |= {("Housekeeping Task", task) for task in _open_tasks(res.name)}
	for doctype, name in sorted(going):
		names += _records_linking(doctype, name, fresh=fresh)
	kinds = {dt for dt, _dn in names}
	if res.get("group_booking") or "Group Booking" in kinds:
		return _("This booking is part of a group: it cannot be deleted.")
	if (flt(res.get("advance_paid")) > 0 or "Security Deposit" in kinds or "Folio Ledger Entry" in kinds
			# a charge of this stay on someone else's bill
			or any(dt == "Folio" and dn not in folios for dt, dn in names)
			or (folios and (frappe.db.exists("Folio Payment", {"parenttype": "Folio", "parent": ("in", folios)})
			                or frappe.db.exists("Folio Charge", {"parenttype": "Folio", "parent": ("in", folios)})))):
		return _("This booking has payments or charges: it cannot be deleted.")
	fiscal = set(loc.fiscal_doctypes(loc.pack_for(res.property)))
	# a bill closed with nothing on it still took an invoice number
	if kinds & fiscal or (folios and frappe.db.exists(
			"Folio", {"name": ("in", folios), "invoice_number": ("is", "set")})):
		return _("This booking has an invoice or a receipt: it cannot be deleted.")

	def links(**only):
		return frappe.get_all(RECORD, filters={"name": ("in", [dn for dt, dn in names if dt == RECORD]), **only},
		                      fields=["name", "link_id", "state", "late_payment", "expires_at"]) \
			if RECORD in kinds else []
	alive = _("This booking has a live payment link: void it before deleting the booking.")
	if any(link.state == "Paid" or link.late_payment for link in links()):
		return alive
	known = {"Folio", "Housekeeping Task", *_DELETED_WITH_IT, *_UNLINKED, *_KEPT_AS_TRAIL}
	other = sorted(kinds - known)
	if other:
		return _linked_problem(other[0])
	answers = ask_open_links(res.property, links(state="Open")) if ask_gateway else {}
	paying = unsettled_payment(res.name, answers)["state"] if ask_gateway else "none"
	wait = _("Mercado Pago still has a payment of this booking open: wait until it settles.")
	if paying in ("paid", "pending") or any(
			live and (live.get("status") == "paid" or live.get("pending_since")) for live in answers.values()):
		return wait
	still_open = links(state="Open")  # with the dates the gateway just gave
	now = now_datetime()
	if any(link.expires_at and get_datetime(link.expires_at) > now for link in still_open):
		return alive
	undated = [link for link in still_open if not link.expires_at]
	if undated and ask_gateway and all(answers.get(link.link_id, "") is None for link in undated):
		return _("Could not check this booking's payment link with Mercado Pago. Try again in a moment.")
	if undated and (ask_gateway or fresh or not gateway_tells(res.property)):
		return alive
	if paying == "silent" or None in answers.values():
		return wait
	return None


def _lock_to_delete(reservation: str):
	"""The booking, its row and its bills' held: a payment posts to the folio, so
	one on its way waits behind the delete."""
	res = frappe.get_doc("Reservation", reservation, for_update=True)
	for folio in frappe.get_all("Folio", filters={"reservation": res.name}, pluck="name"):
		frappe.db.get_value("Folio", folio, "name", for_update=True)
	return res


def _delete_whole(reservation: str) -> None:
	"""Delete a booking _delete_problem found nothing against, with what goes with
	it: its empty bills and dead links, its open tasks. No commit: it belongs to
	the caller's transaction (delete_reservation, the night audit)."""
	folios = frappe.get_all("Folio", filters={"reservation": reservation}, pluck="name")
	# each bill by its name: an empty list in a filter would match links with no bill
	for by in [*({"folio": folio} for folio in folios), {"reservation": reservation}]:
		for link in frappe.get_all("Payment Link Record", filters=by, pluck="name"):
			_delete_keeping_trail("Payment Link Record", link)
	for folio in folios:
		_delete_keeping_trail("Folio", folio)
	for task in _open_tasks(reservation):
		# an inspection of this clean, done or on its way out too, lets go of it
		frappe.db.set_value("Housekeeping Task", {"clean_task": task}, "clean_task", None, update_modified=False)
		_delete_keeping_trail("Housekeeping Task", task)
	frappe.db.set_value("Housekeeping Task", {"reservation": reservation}, "reservation", None, update_modified=False)
	for doctype in _UNLINKED:
		frappe.db.set_value(doctype, {"reservation": reservation}, "reservation", None, update_modified=False)
	frappe.db.delete("Assistant Change Request", {"reservation": reservation})
	# every link was settled above; without force the action log would hold it
	from kamra.kamra.doctype.reservation.reservation import delete_for_good
	delete_for_good(reservation)
	_drop_bells("Reservation", reservation)


def purge_stale_waitlist(reservation: str) -> str | None:
	"""The night audit's delete of a waitlist entry whose dates went by: the rule of
	the button, without asking the gateway. Why it stays, or None once gone."""
	res = _lock_to_delete(reservation)
	problem = _delete_problem(res, ask_gateway=False, fresh=True)
	if not problem:
		_delete_whole(res.name)
	return problem


@frappe.whitelist(methods=["POST"])
@require_perm("Reservation", "delete")
@retry_lost_race(entry_only=False)
def delete_reservation(reservation: str):
	"""Delete a booking for real - one that was cancelled, waitlisted or never
	confirmed and holds nothing (_delete_problem says why not). Its empty
	bill and dead payment links go with it; its conversations stay in the
	inbox, unlinked; open housekeeping tasks go, done ones stay unlinked; the
	guest is never touched. Frappe keeps a copy in Deleted Document."""
	from kamra.kamra.doctype.reservation.reservation import lock_property_for_inventory
	if not frappe.db.exists("Reservation", reservation):
		frappe.throw(_("This booking no longer exists."), frappe.DoesNotExistError)
	res = frappe.get_doc("Reservation", reservation)
	# the gateway first, holding no lock: core may take seconds per link, and the
	# hotel's bookings, changes and channel deliveries must not wait on it
	try:
		problem = _delete_problem(res, ask_gateway=True, fresh=False)
	finally:
		# only asked how its links stand: a lost transaction may ask again
		frappe.flags.kamra_no_way_back = False
	# nothing written yet but what the gateway said of its links, true whatever
	# comes next. And a new transaction, so the checks below read what is committed
	# now and not the snapshot taken before the gateway answered
	frappe.db.commit()  # nosemgrep: frappe-manual-commit -- only the links' dates so far; see above
	if problem:
		frappe.throw(problem, frappe.ValidationError)
	lock_property_for_inventory(res.property)  # the first thing it reads: what comes next is as of now
	if not frappe.db.get_value("Reservation", reservation, "name", for_update=True):
		frappe.throw(_("This booking no longer exists."), frappe.DoesNotExistError)  # another click got here first
	res = _lock_to_delete(reservation)
	# everything again, under the locks, live and without the network
	problem = _delete_problem(res, ask_gateway=False, fresh=True)
	if problem:
		frappe.throw(problem, frappe.ValidationError)
	# the log names a record that still exists; it stays, the name as text
	from kamra.savings import log_action
	log_action("delete_reservation", "Reservation", res.name, res.property,
	           rationale=f"{res.name} ({res.status}) deleted")
	_delete_whole(res.name)
	return {"ok": True, "deleted": res.name}


@frappe.whitelist(methods=["POST"])
@require_roles("Front Desk")
@retry_lost_race(turn=stay_property)
def reverse_check_in(reservation: str, reason: str, pin: str | None = None):
	"""Undo a check-in made by mistake (wrong guest, wrong room), the same
	business day and before anything else is posted or paid. The stay goes
	back to Confirmed (arrival) with its room and what was paid before
	arriving, as an advance again; the room is released and marked
	Dirty so housekeeping inspects it before it is sold again. From there
	the desk checks the guest in again or cancels the booking."""
	from kamra.authz import require_cashier_pin
	reason = (reason or "").strip()
	if not reason:
		frappe.throw(_("Say why the check-in is being reversed."))
	doc = frappe.get_doc("Reservation", reservation)
	blocker = _reverse_check_in_blocker(doc)
	if blocker:
		frappe.throw(blocker)
	require_cashier_pin(doc.property, pin)
	# the platform's payment the check-in posted comes off with it (R5)
	from kamra.channel_payments import reverse_platform_payment
	reverse_platform_payment(doc, reason)
	from kamra.ledger import return_advances_to_deposit
	return_advances_to_deposit(doc.name)
	rooms = doc._occupied_rooms(checking_in=False)
	doc.status = "Confirmed"
	frappe.flags.kamra_status_transition = True
	try:
		doc.save(ignore_permissions=True)
	finally:
		frappe.flags.kamra_status_transition = False
	doc.db_set({"actual_check_in": None, "checked_in_at": None, "checked_in_by": None},
	           update_modified=False)
	# nobody is in house: the next check-in stamps everyone's arrival again
	for occ in doc.get("occupants") or []:
		if occ.get("arrived_at"):
			occ.db_set("arrived_at", None, update_modified=False)
	for room in rooms:
		if frappe.db.get_value("Room", room, "housekeeping_status") == "Out of Order":
			frappe.db.set_value("Room", room, "occupancy_status", "Vacant")
		else:
			from kamra.housekeeping import set_room_status
			set_room_status(room, "Dirty", occupancy="Vacant")
	key_result = _revoke_stay_keys(doc, rooms)
	from kamra.savings import log_action
	log_action("reverse_check_in", "Reservation", doc.name, doc.property,
	           rationale=f"{doc.guest_name}: {reason}")
	return {"ok": True, "reservation": doc.name, "status": doc.status,
	        "key_result": key_result}


def _revoke_stay_keys(doc, rooms: list[str]) -> dict | None:
	"""Cancel the stay's keys for every room it held on a connected lock
	system (door_lock revoke_keys). The manual adapter has nothing to call:
	the desk collects the cards. A connector failure is shown, never raised."""
	from kamra.door_lock import get_adapter
	adapter = None
	try:
		adapter = get_adapter(doc.property)
		if adapter.key == "manual" or not adapter.supports_revoke or not rooms:
			return None
		results = [adapter.revoke_keys(doc.property, doc.name, room) for room in rooms]
	except Exception:
		key = adapter.key if adapter else None
		from kamra.privacy import guest_traceback
		frappe.log_error(title=f"Door lock {key} revoke_keys failed", message=guest_traceback(doc))
		return {"ok": False, "adapter": key, "manual": False,
		        "message": _("The lock system did not answer. Cancel the keys at the encoder.")}
	ok = all(r.ok for r in results)
	message = next((r.message for r in results if not r.ok), results[-1].message)
	from kamra.savings import log_action
	log_action("revoke_keys", "Reservation", doc.name, doc.property,
	           rationale=f"check-in reversed, keys for {', '.join(rooms)} via "
	                     f"{adapter.key}: {'ok' if ok else 'failed'}")
	return {"ok": ok, "adapter": adapter.key,
	        "manual": any(r.manual for r in results), "message": message}


@frappe.whitelist(methods=["POST"])
@require_perm("Reservation", "reinstate_checkout")
@retry_lost_race(turn=stay_property)
def reinstate_checkout(reservation: str, reason: str, pin: str | None = None):
	"""Undo a checkout made by mistake, the same business day: before the
	night audit runs. Each bill closed at checkout has its invoice
	cancelled the auditable way (the number goes to the Cancelled Invoice
	register; where the country needs it, a credit note is issued), a
	company bill comes back off the company's account, and the guest is
	in house again in the same room. Refused once the night audit has run,
	when someone else is in the room, or when the company has paid."""
	from kamra.authz import require_cashier_pin
	from kamra.folio import cancel_invoice
	from kamra.ledger import reverse_city_ledger_transfer

	reason = (reason or "").strip()
	if not reason:
		frappe.throw(_("Say why the checkout is being undone."))
	doc = frappe.get_doc("Reservation", reservation)
	if doc.status != "Checked Out":
		frappe.throw(_("Only a checked-out stay can be reinstated."))
	require_cashier_pin(doc.property, pin)
	from kamra.business_date import get_business_date
	from kamra.kamra.doctype.reservation.reservation import villa_lockout_bookings
	bd = get_business_date(doc.property)
	out_bd = doc.get("check_out_business_date")
	if not out_bd or str(out_bd) != str(bd):
		frappe.throw(_("The night audit has run since this checkout, so it can't "
		              "be undone. Make a new booking, or ask Finance to correct the bills."))
	# the room may already be re-let: a guest in house, or today's arrival
	# given it. The overlap guard on save misses a stay that ended today.
	rooms = doc._occupied_rooms(checking_in=False)
	taken = rooms and frappe.db.sql(
		"""SELECT name FROM `tabReservation` WHERE name != %s AND room IN %s
		   AND (status = 'Checked In'
		        OR (status IN ('Confirmed', 'Held') AND check_in_date <= %s))
		   LIMIT 1""", (doc.name, tuple(rooms), bd), as_dict=True)
	taken = taken or villa_lockout_bookings(doc.property, doc.room_type, bd,
	                                        add_days(bd, 1), exclude=doc.name, limit=1)
	if taken:
		frappe.throw(_("The room has been given to {0} since the checkout, so it "
		              "can't be undone. Move that stay first, or make a new booking.").format(
			taken[0].name))
	# only the bills this checkout closed (since the last night audit) or
	# left open; a bill settled earlier in the stay keeps its invoice and
	# its company account entry
	day_start = frappe.db.get_value(
		"Night Audit Run", {"property": doc.property, "status": ("!=", "Draft")},
		"creation", order_by="creation desc")
	folios = [f for f in frappe.get_all(
		"Folio", filters={"reservation": doc.name},
		fields=["name", "status", "invoice_number", "closed_on"])
		if f.status != "Closed" or not day_start
		or (f.closed_on and get_datetime(f.closed_on) >= get_datetime(day_start))]
	cancelled, brought_back = [], 0.0
	for f in folios:
		if f.status == "Closed" and f.invoice_number:
			cancelled.append(cancel_invoice(f.name, f"Checkout reinstated: {reason}")["cancelled"])
	for f in folios:
		brought_back += reverse_city_ledger_transfer(f.name, reason)
	doc.status = "Checked In"
	frappe.flags.kamra_status_transition = True
	try:
		doc.save(ignore_permissions=True)
	finally:
		frappe.flags.kamra_status_transition = False
	from kamra.savings import log_action
	log_action("reinstate_checkout", "Reservation", doc.name, doc.property,
	           rationale=f"{doc.guest_name}: {reason}"
	                     + (f"; invoices cancelled {', '.join(cancelled)}" if cancelled else ""))
	warnings = []
	if doc.get("booked_check_out_date"):
		# the early departure freed the nights it did not use; they may be sold
		warnings.append(_("The stay still ends on {0}, as it was shortened: the nights up to {1} are on sale. If the "
		                  "guest stays, change the dates now.").format(
			formatdate(doc.check_out_date), formatdate(doc.booked_check_out_date)))
	if frappe.db.get_value("Security Deposit", {"reservation": doc.name, "status": "Withheld"}):
		warnings.append(_("The security deposit was applied to the bill at checkout and "
		                  "stays applied. Take a new deposit if the guest needs one."))
	if frappe.db.get_value("Property", doc.property, "id_retention") == "Verify & Discard":
		warnings.append(_("The guest's ID was discarded at checkout. Capture it again "
		                  "in the check-in steps."))
	return {"ok": True, "reservation": doc.name, "status": doc.status,
	        "cancelled_invoices": cancelled, "from_city_ledger": round(brought_back, 2),
	        "warnings": warnings}


@frappe.whitelist()
@require_perm("Reservation", "check_in_out")
@retry_lost_race(turn=stay_property)
def check_out(reservation: str, credit_override_reason: str | None = None,
              early_reason: str | None = None, early_fee: str | None = None, close_bills: int | str = 0):
	"""Check a guest out. What the company pays moves to the city ledger,
	after the property's credit control: a warning comes back in
	`credit_warnings`; a block refuses (CREDIT_BLOCKED) unless Finance or a
	Hotel Admin passes `credit_override_reason` (logged). Agents can't
	override.

	Leaving before the booked date: pass `early_reason` and the stay is
	first shortened to today with the property's early-departure charge
	(early_departure, below). Without it, a property whose charge is not
	"All Nights" refuses, so unused nights are never billed by accident;
	under "All Nights" every booked night is billed as before.

	While a card payment of a stay the platform's virtual card pays is asked whose card it was
	(card_asks, D-HR-169), it does not leave: out, Today would no longer ask it and the card could
	stay uncharged. Several at once from Today (bulk_stays), the end of day, a group and the automatic one go
	through here (checkout.settle_and_check_out).

	`give_back`: what of the money paid outside Kamra is to be given back, as the check-out sheet says it; and, of a stay
	whose guest paid what the platform's virtual card had to, that the card is still to charge and that goes back after.

	`close_bills`: the check-out sheet's own; the stay's settled bills close with it (checkout.close_settled_bills). The
	other ways out above do not ask for it and leave them open."""
	doc = frappe.get_doc("Reservation", reservation)
	from kamra.channel_payments import CARD_LEFT_ON, card_asks, leaves_uncharged, left_uncharged_said, outside_asks
	if card_asks(doc) or outside_asks(doc):
		frappe.throw(_("Answer first, on the booking, whose card the payment was."))
	from kamra.checkout import apply_early_departure, early_departure_plan
	if (early_reason or "").strip():
		apply_early_departure(doc.name, early_reason, early_fee)
		doc = frappe.get_doc("Reservation", reservation)
	else:
		plan = early_departure_plan(doc)
		if plan and plan["policy"] != "All Nights":
			frappe.throw(
				_("{0} is leaving {1} night(s) early (booked to {2}). Give the reason "
				  "(early_reason) so the stay is shortened and the property's early "
				  "departure charge ({3}) applies.").format(
					doc.guest_name, plan["unused_nights"], plan["booked_check_out"],
					_(plan["policy"])),
				title=_("Leaving early"))
	from kamra.checkout import assert_no_open_bills, settle_elsewhere, to_give_back
	assert_no_open_bills(doc)
	elsewhere = settle_elsewhere(doc.name)
	if elsewhere:
		doc = frappe.get_doc("Reservation", reservation)
	credit = _assert_settled(doc, credit_override_reason)
	# a held security deposit that the settled bill used up is recorded as
	# applied, so the Deposit ledger doesn't keep a departed guest's money
	from kamra.deposit import apply_held_to_bill
	apply_held_to_bill(doc)
	# its virtual card not charged, the guest having paid it: it stays to collect once they are gone (D-HR-170)
	doc.set(CARD_LEFT_ON, frappe.utils.now_datetime() if leaves_uncharged(doc) else None)
	doc.status = "Checked Out"
	doc.flags.kamra_check_out = True  # passed the checks above (Reservation.validate)
	doc.save(ignore_permissions=True)
	_scrub_stay_ids(doc)
	from kamra.savings import log_action
	log_action("check_out", "Reservation", doc.name, doc.property,
	           rationale=f"{doc.guest_name} departed")
	out = {"ok": True, "reservation": doc.name}
	if credit:
		out["credit_warnings"] = [
			{"company": c["company"], "reasons": c["reasons"],
			 "overridden": bool(c.get("overridden"))} for c in credit]
	if back := to_give_back(doc, elsewhere) + left_uncharged_said(doc):
		out["give_back"] = back
	if cint(close_bills):
		from kamra.checkout import close_settled_bills
		close_settled_bills(doc)
	return out


@frappe.whitelist(methods=["POST"])
@require_perm("Folio", "bill")
@retry_lost_race(turn=stay_property)
def early_departure(reservation: str, reason: str, fee: str | None = None):
	"""A guest in house is leaving before the booked date: shorten the stay
	to today through the amend path (availability, channel manager and
	price follow), post the property's early-departure charge for the
	unused nights (None / One Night / All Nights) and log the reason. Then
	settle and check out as usual. `fee` other than the property's policy
	needs Finance or a Hotel Admin. checkout_context shows the plan
	(`early_departure`) before anything changes."""
	from kamra.crs import assert_property_access
	assert_property_access(frappe.db.get_value("Reservation", reservation, "property"))
	from kamra.checkout import apply_early_departure
	return apply_early_departure(reservation, reason, fee)


HK_SUPERVISOR = "Housekeeping Supervisor"
# who oversees rooms: the supervisor, the desk, and the property's admins
_ROOM_SUPERVISORS = {HK_SUPERVISOR, "Front Desk", "Hotel Admin",
                     "System Manager", "Kamra Agent"}
# what an attendant may set by hand; passing a room (Inspected / Ready) or
# taking it out of order is a supervisor's call
_ATTENDANT_STATUSES = {"Clean", "Dirty"}


def _offline_conflict(what: str, expected: str | None, current: str | None,
                      wanted: str, context: str) -> None:
	"""A change made offline carries the status it was made from. Someone
	else changed it meanwhile (and not already to the same thing): refuse,
	so the later change on the server is never overwritten. `context` is the
	translation context of the status ("room status", "task status")."""
	if expected is None or (current or "") == expected or current == wanted:
		return
	frappe.throw(_("{0} is {1} now (it was {2} when you changed it offline), so "
	               "your change to {3} was not applied.").format(
		what, _(current or "-", context=context), _(expected or "-", context=context),
		_(wanted, context=context)))


def _is_room_supervisor() -> bool:
	return frappe.session.user == "Administrator" or \
		bool(_ROOM_SUPERVISORS & set(frappe.get_roles()))


def assert_may_set_room_status(before: str | None, status: str | None) -> None:
	"""An attendant marks a room Clean or Dirty; passing it, taking it out of
	order or putting it back in service is a supervisor's call."""
	if _is_room_supervisor():
		return
	if status not in _ATTENDANT_STATUSES:
		frappe.throw(
			_("Only a housekeeping supervisor can set a room to {0}.").format(
				_(status or "-", context="room status")),
			frappe.PermissionError)
	if before == "Out of Order":
		frappe.throw(_("Only a housekeeping supervisor can put a room back in service."), frappe.PermissionError)


@frappe.whitelist(methods=["POST"])
@require_perm("Room", "update_rooms")
@retry_lost_race(turn=property_of("Room", "room"))
def set_housekeeping_status(room: str, status: str, expected: str | None = None):
	"""Change a room's housekeeping status - role, property and DocPerm
	checked (#99): an attendant can mark Clean / Dirty, only a supervisor
	can pass a room or take it out of order, nobody can touch a room of a
	property they aren't assigned to, and removing Write on Room in the
	role permissions actually removes the ability. `expected` (a change
	queued offline, #228): refused if the room's status moved on since."""
	allowed = {"Clean", "Dirty", "Inspected", "Ready", "Out of Order"}
	if status not in allowed:
		frappe.throw(_("Invalid status. Use one of {0}").format(sorted(allowed)))
	r = frappe.db.get_value("Room", room, ["property", "housekeeping_status", "room_number"],
	                        as_dict=True)
	if not r:
		frappe.throw(_("Room {0} not found.").format(room), frappe.DoesNotExistError)
	from kamra.crs import assert_property_access
	assert_property_access(r.property)
	frappe.has_permission("Room", "write", doc=room, throw=True)
	assert_may_set_room_status(None, status)
	_offline_conflict(_("Room {0}").format(r.room_number or room), expected, r.housekeeping_status, status,
	                  "room status")
	assert_may_set_room_status(r.housekeeping_status, status)
	from kamra.housekeeping import set_room_status
	set_room_status(room, status)  # and its clean, also when it already was so
	if status == r.housekeeping_status:
		return {"ok": True, "room": room, "status": status}
	from kamra.savings import log_action
	log_action("room_status", "Room", room, r.property,
	           rationale=f"{r.housekeeping_status or '-'} → {status}")
	if "Out of Order" in (status, r.housekeeping_status):
		# in or out of sale: set_value skips the Room hooks, so the channels
		# are told here, as a booking tells them
		from kamra.channel_manager import enqueue_property_push
		enqueue_property_push(r.property)
	if status == "Out of Order":
		# set_value skips the Room hooks, so the bell is told here
		from kamra.notifications import room_out_of_order
		room_out_of_order(r.property, room)
	return {"ok": True, "room": room, "status": status}


@frappe.whitelist()
@require_perm("Room", "view_board")
def room_board(property: str):
	"""Every room at a glance for housekeeping: status, occupancy, who is in
	it, and its open task - the board the desk has, inside the Housekeeping
	module (#99). An attendant marks rooms Clean or Dirty on it; can_supervise
	tells who does the rest."""
	from kamra.crs import assert_property_access
	assert_property_access(property)
	rooms = frappe.get_all(
		"Room", filters={"property": property},
		fields=["name", "room_number", "room_type", "floor",
		        "housekeeping_status", "occupancy_status"],
		order_by="room_number asc",
	)
	in_house = {
		r.room: r for r in frappe.get_all(
			"Reservation",
			filters={"property": property, "status": "Checked In",
			         "room": ("is", "set")},
			fields=["room", "guest_name", "check_out_date", "is_day_use",
			        "planned_check_out_time", "status"])}
	tasks = {}
	for t in frappe.get_all(
			"Housekeeping Task",
			filters={"property": property,
			         "status": ("in", ["Pending", "In Progress"])},
			fields=["name", "room", "task_type", "status", "priority",
			        "assigned_to_user", "due_by"],
			order_by="creation asc"):
		tasks.setdefault(t.room, t)
	names = {u.name: u.full_name for u in frappe.get_all(
		"User", filters={"name": ("in", list({t.assigned_to_user for t in
		                                      tasks.values() if t.assigned_to_user}))},
		fields=["name", "full_name"])} if tasks else {}
	# a room held out of service today (Room Blocks), as the Room Board shows it
	today = getdate(nowdate())
	blocks = {}
	for b in frappe.get_all(
			"Room Block",
			filters={"property": property, "block_status": "Active",
			         "from_date": ("<=", today), "to_date": (">", today)},
			fields=["room", "reason", "to_date"], order_by="from_date asc"):
		blocks.setdefault(b.room, b)
	for r in rooms:
		stay = in_house.get(r.name)
		r["guest_name"] = stay.guest_name if stay else None
		b = blocks.get(r.name)
		r["block"] = {"reason": b.reason, "to_date": str(b.to_date)} if b else None
		# Day-use is due only once its planned ETD has passed; overnight
		# stays stay date-based (checkout date ≤ today).
		from kamra.day_use import is_due_out as _is_due_out
		r["due_out"] = bool(stay and _is_due_out(stay))
		# a day-use room turns the same day: housekeeping plans on its slot
		r["day_use"] = bool(stay and stay.is_day_use)
		r["etd"] = hhmm(stay.planned_check_out_time) \
			if stay and stay.planned_check_out_time else None
		t = tasks.get(r.name)
		r["task"] = {
			"name": t.name, "type": t.task_type, "status": t.status,
			"priority": t.priority,
			"assignee": names.get(t.assigned_to_user) or t.assigned_to_user,
		} if t else None
	from kamra.floors import floors_for
	room_types = [{"name": t.name, "room_type_name": t.room_type_name} for t in frappe.get_all(
		"Room Type", filters={"property": property}, fields=["name", "room_type_name"],
		order_by="room_type_name asc")]
	return {"rooms": rooms, "can_supervise": _is_room_supervisor(),
	        "floors": floors_for(property), "room_types": room_types}


@frappe.whitelist()
@require_perm("Room", "view_tape")
def availability_calendar(property: str, start_date: str | None = None, days: int = 14):
	"""Per room-type, per date: rooms available and the 2-adult rate.
	Powers the calendar view and, later, the agent's availability tool."""
	from kamra.group_blocks import block_hold_by_night
	from kamra.kamra.doctype.reservation.reservation import villa_locked_nights
	from kamra.pricing import occupancy_rate, season_adjust
	from kamra.public_api import ROOM_TYPE_ORDER
	from kamra.siu.availability import (capacity_by_night, has_active_sius,
	                                    unsold_by_night)

	start = start_date or nowdate()
	days = min(int(days), 31)
	dates = [add_days(start, i) for i in range(days)]

	room_types = frappe.get_all(
		"Room Type",
		filters={"property": property, "disabled": 0},
		fields=["name", "room_type_name", "base_price"],
		order_by=ROOM_TYPE_ORDER,
	)
	from frappe.utils import getdate

	end = add_days(start, days)
	rows = []
	for rt in room_types:
		rt_doc = frappe.get_doc("Room Type", rt.name)

		def _display_rate(date, rt_doc=rt_doc, rt_name=rt.name):
			"""The 2-adult shelf rate for one night. Priced per night rather
			than once for the range, so a day-scoped rule (small-group
			pricing, a weekend season) shows on the right columns."""
			return float(season_adjust(
				property, date, occupancy_rate(rt_doc, 2, 0, date), rt_name,
				adults=2, children=0))

		# nights the villa <-> room lockout or a group block takes off sale
		locked = villa_locked_nights(property, rt.name, start, end)
		held = block_hold_by_night(property, rt.name, dates)
		if has_active_sius(property, rt.name):
			caps = capacity_by_night(property, rt.name, start, end)
			total = max(caps) if caps else 0
			cells = []
			for i, date in enumerate(dates):
				cap = caps[i] if i < len(caps) else 0
				cells.append({
					"date": str(date),
					"available": 0 if str(date) in locked
					else max(0, cap - held.get(str(date), 0)),
					"rate": _display_rate(date),
				})
		else:
			total = frappe.db.count(
				"Room",
				{"property": property, "room_type": rt.name},
			)
			bookings = frappe.get_all(
				"Reservation",
				filters={
					"room_type": rt.name,
					"status": ("in", LIVE_STATUSES),
					"check_in_date": ("<", end),
					"check_out_date": (">", start),
				},
				fields=["check_in_date", "check_out_date"],
			)
			cells = []
			for date in dates:
				d = getdate(date)
				taken = sum(
					1 for b in bookings
					if getdate(b.check_in_date) <= d < getdate(b.check_out_date)
				)
				cells.append({
					"date": str(date),
					"available": 0 if str(date) in locked
					else max(0, total - taken - held.get(str(date), 0)),
					"rate": _display_rate(date),
				})
		# stays with no room number take no physical room, but are sold
		unsold = unsold_by_night(property, rt.name, dates)
		if unsold is not None:
			for cell, left in zip(cells, unsold):
				cell["available"] = min(cell["available"], left)
		rows.append({
			"room_type": rt.name,
			"room_type_name": rt.room_type_name,
			"total_rooms": total,
			"cells": cells,
		})
	return {"start": str(start), "days": days, "dates": [str(d) for d in dates],
	        "room_types": rows}


@frappe.whitelist()
@require_perm("Room", "view_tape")
def tape_chart(property: str, start_date: str | None = None, days: int = 14):
	"""Rooms × dates grid with reservation bars - the front desk's home. Every
	stay that takes its room has a bar: one waiting for its payment, and one
	past its departure date (overdue) whose guest has not left."""
	from frappe.utils import getdate

	from kamra.business_date import hotel_today

	today = hotel_today(property, nowdate())
	start = getdate(start_date or today)
	days = min(int(days), 31)
	end = add_days(start, days)

	rooms = frappe.get_all(
		"Room", filters={"property": property},
		fields=["name", "room_number", "room_type", "housekeeping_status",
		        "occupancy_status", "floor"],
		order_by="room_type asc, room_number asc",
	)
	# room-type labels (accordion headers show the name, not the Link id)
	rt_names = {
		rt.name: rt.room_type_name for rt in frappe.get_all(
			"Room Type", filters={"property": property},
			fields=["name", "room_type_name"])}
	for r in rooms:
		r["room_type_name"] = rt_names.get(r.room_type, r.room_type)
	bookings = frappe.get_all(
		"Reservation",
		filters={
			"property": property, "room": ("is", "set"),
			"status": ("in", LIVE_STATUSES),
			"check_in_date": ("<", end),
		},
		or_filters=[["check_out_date", ">", start], *(
			[["status", "=", "Checked In"]] if start <= getdate(today) else [])],
		fields=["name", "room", "guest", "guest_name", "status",
		        "check_in_date", "check_out_date", "is_day_use", "adults",
		        "planned_check_in_time", "planned_check_out_time",
		        "precheckin_status", "source", "booking_type", "company",
		        "travel_agent", "group_booking"],
	)
	# VIP flag rides in from the guest profile (one lookup per distinct guest)
	guests = {b.guest for b in bookings if b.guest}
	vip = set(frappe.get_all(
		"Guest", filters={"name": ("in", list(guests)), "vip": 1},
		pluck="name")) if guests else set()
	by_room = {}
	for b in bookings:
		b["vip"] = 1 if b.guest in vip else 0
		b["overdue"] = int(b.status == "Checked In" and str(b.check_out_date) < today)
		by_room.setdefault(b.room, []).append(b)
	# rooms held out of sale (house use, VIP, maintenance) draw as bands too
	blocks = frappe.get_all(
		"Room Block",
		filters={
			"property": property, "block_status": "Active",
			"from_date": ("<", end), "to_date": (">", start),
		},
		fields=["name", "room", "reason", "from_date", "to_date", "note"],
	)
	blocks_by_room = {}
	for k in blocks:
		blocks_by_room.setdefault(k.room, []).append(k)
	for r in rooms:
		r["bookings"] = by_room.get(r.name, [])
		r["blocks"] = blocks_by_room.get(r.name, [])

	# changeover conflicts: same room turns over today and the incoming
	# guest lands before (or within the hk buffer of) the outgoing one
	conflicts = []
	for r in rooms:
		by_date_out = {str(b.check_out_date): b for b in r["bookings"]
		               if b.planned_check_out_time}
		for b in r["bookings"]:
			out = by_date_out.get(str(b.check_in_date))
			if not out or out.name == b.name or not b.planned_check_in_time:
				continue
			eta = hhmm(b.planned_check_in_time)
			etd = hhmm(out.planned_check_out_time)
			# both have to be clock times: None <= "10:00" raises
			if eta and etd and eta <= etd:
				conflicts.append({
					"room": r.name, "room_number": r.room_number,
					"date": str(b.check_in_date),
					"out_res": out.name, "out_guest": out.guest_name,
					"etd": etd,
					"in_res": b.name, "in_guest": b.guest_name,
					"eta": eta,
				})

	# The bars and the stay panel keep the first five characters of these.
	# Done after the conflict scan: a midnight timedelta is falsy, and the
	# scan still treats that as "no time".
	for b in bookings:
		b["planned_check_in_time"] = hhmm(b.planned_check_in_time)
		b["planned_check_out_time"] = hhmm(b.planned_check_out_time)

	# the day-by-day house position: sold vs capacity vs the overbooking
	# ceiling, plus the demand tier the pricing engine is applying
	from kamra.pricing import demand_tier, forecast_occupancy
	prop_ob = float(frappe.get_cached_doc("Property", property)
	                .get("overbooking_pct") or 0)
	capacity = len(rooms)
	position = []
	for i in range(days):
		d = str(add_days(start, i))
		occ = forecast_occupancy(property, d)
		sold = round(occ * capacity / 100) if capacity else 0
		tier = demand_tier(property, "", d, occupancy=occ)
		position.append({
			"date": d, "sold": sold, "capacity": capacity,
			"occupancy": occ,
			"limit": int(capacity * (1 + prop_ob / 100)),
			"overbooked": sold > capacity,
			"premium_pct": tier["premium_pct"] if tier else 0,
			"min_rate": tier["min_rate"] if tier else 0,
		})

	return {
		"start": str(start), "days": days, "today": today,
		"dates": [str(add_days(start, i)) for i in range(days)],
		"rooms": rooms,
		"position": position,
		"conflicts": conflicts,
	}


@frappe.whitelist(methods=["POST"])
@require_perm("Reservation", "handle_stays")
@retry_lost_race
def send_precheckin_link(reservation: str, channel: str = "WhatsApp"):
	"""Send the guest their self check-in link (mints a token if needed). Sends
	over a connected channel when there is one; otherwise returns the link for
	the desk to share. Marks when it went out so the arrivals board can show it;
	a link nobody was sent is not marked."""
	res = frappe.db.get_value(
		"Reservation", reservation,
		["name", "property", "guest", "guest_name", "precheckin_token"],
		as_dict=True)
	if not res:
		frappe.throw(_("Reservation not found."))
	if not res.precheckin_token:
		# the same one if the request is made again: the guest may already have it
		res.precheckin_token = frappe.flags.setdefault(
			f"kamra_precheckin_{reservation}", frappe.generate_hash(length=32))
		frappe.db.set_value("Reservation", reservation, "precheckin_token",
		                    res.precheckin_token)

	link = f"{frappe.utils.get_url()}/kamra/checkin/{res.precheckin_token}"
	phone = frappe.db.get_value("Guest", res.guest, "phone") if res.guest else None
	sent = False
	if phone:
		try:
			from kamra.agents_channels import send_outbound
			from kamra.guest_text import blocks, guest_language
			lang = guest_language(frappe.get_doc("Reservation", reservation))
			# send_outbound reports a dropped message ({"sent": False}) rather
			# than raising, e.g. when no channel is connected
			out = send_outbound(res.property, channel, phone, blocks(
				_("Hello, {0}:", lang=lang).format(res.guest_name),
				_("Check in online before you arrive and skip the front-desk queue:", lang=lang),
				link))
			sent = bool(out and out.get("sent"))
		except LOST:
			raise  # it may have gone out: never told as not sent
		except Exception:
			sent = False  # no live channel; fall back to returning the link

	if sent:
		frappe.db.set_value("Reservation", reservation, "precheckin_link_sent",
		                    frappe.utils.now_datetime())
	from kamra.savings import log_action
	log_action("send_precheckin_link", "Reservation", reservation, res.property,
	           minutes_saved=2,
	           rationale=f"Self check-in link {'sent via ' + channel if sent else 'generated'}")
	frappe.db.commit()  # nosemgrep: frappe-manual-commit -- persists the completed operation before returning to an external/public caller; reviewed as intentional
	return {"ok": True, "link": link, "sent": sent,
	        "channel": channel if sent else None}


@frappe.whitelist(methods=["POST"])
@require_perm("Reservation", "handle_stays")
@retry_lost_race(turn=stay_property)
def set_stay_times(reservation: str, eta: str | None = None,
                   etd: str | None = None):
	"""Set the planned arrival (ETA) and departure (ETD) times for any stay.
	These drive the hotel-position view on the tape chart: back-to-back
	rooms conflict when the incoming guest lands before the outgoing one
	leaves, and the day's arrival flow is planned around them.

	On a day-use stay the times also re-price an hourly or block rate plan
	(same write path as booking — Reservation.save → apply_pricing)."""
	doc = frappe.get_doc("Reservation", reservation)
	eta, etd = _stay_slot(str(doc.check_in_date), str(doc.check_out_date),
	                      eta, etd)
	if cint(doc.is_day_use):
		doc.planned_check_in_time = eta or None
		doc.planned_check_out_time = etd or None
		doc.save(ignore_permissions=True)
		frappe.db.commit()  # nosemgrep: frappe-manual-commit -- persists the completed operation before returning to an external/public caller; reviewed as intentional
		return {"ok": True, "amount_after_tax": float(doc.amount_after_tax or 0)}
	frappe.db.set_value("Reservation", reservation, {
		"planned_check_in_time": eta or None,
		"planned_check_out_time": etd or None,
	})
	frappe.db.commit()  # nosemgrep: frappe-manual-commit -- persists the completed operation before returning to an external/public caller; reviewed as intentional
	return {"ok": True}


@frappe.whitelist(methods=["POST"])
@require_perm("Reservation", "handle_stays")
@retry_lost_race(turn=stay_property)
def set_day_use_times(reservation: str, from_time: str, to_time: str):
	"""Set planned check-in/out times for a day-use booking (drives the hourly
	tape view)."""
	return set_stay_times(reservation, from_time, to_time)


OCCUPANCY_ON_BOOKS_MAX_NIGHTS = 90


@frappe.whitelist()
@require_roles("Revenue Manager")
def occupancy_on_books(property: str, start_date: str, end_date: str | None = None):
	"""Occupancy on the books per night, start_date to end_date (both
	nights included, at most 90): confirmed and in-house reservations over
	all rooms, as pricing's hurdle tiers see it. Rooms on the books, not a
	forecast."""
	from kamra.pricing import forecast_occupancy
	start = getdate(start_date)
	end = getdate(end_date or start_date)
	nights = (end - start).days + 1
	if nights < 1:
		frappe.throw(_("The end date is before the start date."))
	if nights > OCCUPANCY_ON_BOOKS_MAX_NIGHTS:
		frappe.throw(_("Ask for {0} nights or fewer at a time.").format(
			OCCUPANCY_ON_BOOKS_MAX_NIGHTS))
	# ponytail: one count query per night, fine at 90 nights; one grouped
	# query if the cap ever goes up
	return {
		"property": property,
		"rooms": frappe.db.count("Room", {"property": property}),
		"nights": [{"date": str(d), "occupancy_pct": forecast_occupancy(property, d)}
		           for d in (add_days(start, i) for i in range(nights))],
	}


@frappe.whitelist()
@require_perm("Property", "view_briefing")
@reads_only
def position_briefing(property: str, date: str | None = None):
	"""The GM / front-desk position briefing - what Kamra Agent reads out
	at the morning meeting: today's occupancy against the overbooking
	ceiling, arrivals with ETAs, departures with ETDs and balances,
	back-to-back conflicts, the demand tier pricing is applying, and a
	7-day outlook."""
	from frappe.utils import getdate

	from kamra.pricing import demand_tier, forecast_occupancy

	d = str(getdate(date or nowdate()))
	prop = frappe.get_cached_doc("Property", property)
	capacity = frappe.db.count("Room", {"property": property})
	ob_pct = float(prop.get("overbooking_pct") or 0)

	arrivals = frappe.get_all(
		"Reservation",
		filters={"property": property, "check_in_date": d,
		         "status": "Confirmed"},
		fields=["name", "guest_name", "room", "room_type",
		        "planned_check_in_time", "adults", "children",
		        "precheckin_status", "company", "group_booking"],
		order_by="planned_check_in_time asc")
	departures = frappe.get_all(
		"Reservation",
		filters={"property": property, "check_out_date": d,
		         "status": "Checked In"},
		fields=["name", "guest_name", "room",
		        "planned_check_out_time"],
		order_by="planned_check_out_time asc")
	for a in arrivals:
		a["eta"] = hhmm(a.planned_check_in_time) if a.planned_check_in_time else None
		a["planned_check_in_time"] = a["eta"]
		a["room_no"] = (a.room or "").split("-")[-1] or None
	for dep in departures:
		dep["etd"] = hhmm(dep.planned_check_out_time) if dep.planned_check_out_time else None
		dep["planned_check_out_time"] = dep["etd"]
		dep["room_no"] = (dep.room or "").split("-")[-1]
	# what check-out will ask for, unposted nights included
	from kamra.channel_payments import guests_owe, paid_outside_shown
	dep_money = guests_owe(paid_outside_shown(_stay_balances([dep.name for dep in departures])))
	for dep in departures:
		m = dep_money.get(dep.name) or {}
		dep["balance_due"] = None if m.get("unknown") else m.get("due", 0.0)

	# back-to-back: departure and arrival share a room today and the times cross
	conflicts = []
	dep_by_room = {x.room: x for x in departures if x.room and x.etd}
	for a in arrivals:
		out = dep_by_room.get(a.room)
		if out and a["eta"] and a["eta"] <= out["etd"]:
			conflicts.append({
				"room_no": out["room_no"], "out_guest": out.guest_name,
				"etd": out["etd"], "in_guest": a.guest_name, "eta": a["eta"]})

	outlook = []
	for i in range(7):
		day = str(add_days(d, i))
		occ = forecast_occupancy(property, day)
		tier = demand_tier(property, "", day, occupancy=occ)
		outlook.append({"date": day, "occupancy": occ,
		                "premium_pct": tier["premium_pct"] if tier else 0,
		                "min_rate": tier["min_rate"] if tier else 0})

	occ_today = outlook[0]["occupancy"]
	out = {
		"date": d,
		"occupancy": occ_today,
		"sold": round(occ_today * capacity / 100) if capacity else 0,
		"capacity": capacity,
		"overbooking_pct": ob_pct,
		"overbooking_limit": int(capacity * (1 + ob_pct / 100)),
		"arrivals": arrivals,
		"departures": departures,
		"changeover_conflicts": conflicts,
		"demand_tier": ({"premium_pct": outlook[0]["premium_pct"],
		                 "min_rate": outlook[0]["min_rate"]}
		                if outlook[0]["premium_pct"] or outlook[0]["min_rate"]
		                else None),
		"outlook": outlook,
	}
	# the front desk sees no occupancy or rates, as on the dashboard
	# (kamra.dashboards.FIGURE_ROLES); balances due stay, the desk collects them
	from kamra.dashboards import sees_figures
	if not sees_figures():
		for k in ("occupancy", "sold", "overbooking_pct", "overbooking_limit",
		          "demand_tier", "outlook"):
			out.pop(k)
		out["figures_hidden"] = True
	return out


# Demand tiers are a revenue control: the revenue manager and finance set them
# (the Settings -> Revenue card). The desk sells at them and cannot change them.
@frappe.whitelist()
@require_perm("Hurdle Rate", "manage_hurdles")
def hurdle_rates(property: str):
	"""The demand tiers: at each occupancy threshold, the premium applied
	and the minimum sell rate enforced. A row with a room type applies to
	that type only and beats the property-wide row at the same threshold."""
	rows = frappe.get_all(
		"Hurdle Rate", filters={"property": property, "disabled": 0},
		fields=["name", "room_type", "occupancy_from", "premium_pct",
		        "min_rate"],
		order_by="occupancy_from asc")
	names = {r.room_type for r in rows if r.room_type}
	labels = dict(frappe.get_all(
		"Room Type", filters={"name": ("in", list(names))},
		fields=["name", "room_type_name"], as_list=True)) if names else {}
	for r in rows:
		r["room_type_name"] = labels.get(r.room_type) if r.room_type else None
	return rows


@frappe.whitelist(methods=["POST"])
@require_perm("Hurdle Rate", "manage_hurdles", scope={"name": "Hurdle Rate"})
def save_hurdle_rate(property: str, occupancy_from: float,
                     premium_pct: float = 0, min_rate: float = 0,
                     room_type: str | None = None, name: str | None = None):
	if not (0 <= float(occupancy_from) <= 100):
		frappe.throw(_("Occupancy threshold must be between 0 and 100."))
	if float(premium_pct or 0) < 0 or float(min_rate or 0) < 0:
		frappe.throw(_("Premium and hurdle must not be negative."))
	if room_type:
		from kamra.booking_refs import resolve_room_type
		room_type = resolve_room_type(property, room_type)
	doc = (frappe.get_doc("Hurdle Rate", name) if name
	       else frappe.new_doc("Hurdle Rate"))
	doc.update({
		"property": property, "room_type": room_type or None,
		"occupancy_from": float(occupancy_from),
		"premium_pct": float(premium_pct or 0),
		"min_rate": float(min_rate or 0),
	})
	# the role gate above is the permission; Revenue Manager has no DocPerm
	doc.save(ignore_permissions=True)
	return {"ok": True, "name": doc.name}


@frappe.whitelist(methods=["POST"])
@require_perm("Hurdle Rate", "manage_hurdles", scope={"name": "Hurdle Rate"})
def delete_hurdle_rate(name: str):
	frappe.delete_doc("Hurdle Rate", name, ignore_permissions=True)
	return {"ok": True}


@frappe.whitelist()
@require_perm("Room", "view_tape")
def tape_chart_hourly(property: str, date: str | None = None):
	"""Single-day, rooms x hours. Day-use bookings sit at their planned times;
	an overnight stay covering this day shows as a full-width occupied band."""
	from frappe.utils import getdate

	d = getdate(date or nowdate())
	prop = frappe.get_cached_doc("Property", property)

	def _hour(v, default):
		try:
			return int(str(v).split(":")[0])
		except (ValueError, AttributeError):
			return default

	start_h = _hour(prop.get("hourly_view_start"), 6)
	end_h = _hour(prop.get("hourly_view_end"), 23) or 23
	if end_h <= start_h:
		start_h, end_h = 6, 23

	rooms = frappe.get_all(
		"Room", filters={"property": property},
		fields=["name", "room_number", "room_type", "housekeeping_status"],
		order_by="room_type asc, room_number asc")
	rt_names = {rt.name: rt.room_type_name for rt in frappe.get_all(
		"Room Type", filters={"property": property},
		fields=["name", "room_type_name"])}
	for r in rooms:
		r["room_type_name"] = rt_names.get(r.room_type, r.room_type)

	rows = frappe.get_all(
		"Reservation",
		filters={"property": property, "room": ("is", "set"),
		         "status": ("in", LIVE_STATUSES),
		         "check_in_date": ("<=", str(d)),
		         "check_out_date": (">=", str(d))},
		fields=["name", "room", "guest", "guest_name", "status", "is_day_use",
		        "check_in_date", "check_out_date", "planned_check_in_time",
		        "planned_check_out_time", "source", "booking_type", "company",
		        "group_booking", "travel_agent"])
	vipset = set(frappe.get_all(
		"Guest", filters={"name": ("in", [r.guest for r in rows if r.guest] or [""]),
		                  "vip": 1}, pluck="name"))
	by_room = {}
	for b in rows:
		b["vip"] = 1 if b.guest in vipset else 0
		# overnight (multi-day) stay that includes today -> full band, no times
		b["overnight"] = 0 if b.is_day_use else 1
		if b.is_day_use:
			def _hhmm(t, fallback):
				if not t:
					return fallback
				parts = str(t).split(":")
				return f"{int(parts[0]):02d}:{parts[1] if len(parts) > 1 else '00'}"
			b["from_hour"] = _hhmm(b.planned_check_in_time, "10:00")
			b["to_hour"] = _hhmm(b.planned_check_out_time, "18:00")
		by_room.setdefault(b.room, []).append(b)
	for r in rooms:
		r["bookings"] = by_room.get(r.name, [])
	return {"date": str(d), "start_hour": start_h, "end_hour": end_h,
	        "rooms": rooms}


@frappe.whitelist()
@require_perm("Venue Booking", "manage_functions")
def venue_calendar(property: str, start_date: str | None = None, days: int = 14):
	"""Venues × dates with their bookings - the banquet/function diary. Shows
	each venue's schedule so you can see availability and spot conflicts."""
	from frappe.utils import getdate

	start = getdate(start_date or nowdate())
	days = min(int(days), 31)
	end = add_days(start, days)
	venues = frappe.get_all(
		"Venue", filters={"property": property, "disabled": 0},
		fields=["name", "venue_name", "capacity", "base_price"],
		order_by="venue_name asc")
	bookings = frappe.get_all(
		"Venue Booking",
		filters={"property": property,
		         "event_date": ("between", [str(start), str(add_days(end, -1))])},
		fields=["name", "venue", "event_type", "status", "event_date",
		        "start_time", "end_time", "customer_name", "attendees",
		        "quoted_amount", "advance_received"],
		order_by="event_date asc, start_time asc")
	by_venue = {}
	for b in bookings:
		b["start_time"] = str(b.start_time or "")[:5]
		b["end_time"] = str(b.end_time or "")[:5]
		b["event_date"] = str(b.event_date)
		by_venue.setdefault(b.venue, []).append(b)
	for v in venues:
		v["bookings"] = by_venue.get(v.name, [])
	return {
		"start": str(start), "days": days,
		"dates": [str(add_days(start, i)) for i in range(days)],
		"venues": venues,
	}


@frappe.whitelist()
@require_perm("Reservation", "handle_stays")
@retry_lost_race(turn=stay_property)
def move_reservation(reservation: str, new_room: str,
                     reason: str | None = None, confirm_price: int = 0,
                     rate_mode: str = "destination",
                     agreed_rate: float | None = None):
	"""Room move / upgrade - mid-stay or before arrival. Overlap guard re-runs.
	One writer for the tape chart, the reservation drawer and the GRC (#113).

	The new room may be a DIFFERENT room type (e.g. Standard -> Suite): the
	reservation's room type follows the room it moves into, so upgrades and
	downgrades are allowed. If the booking auto-prices, the new type's rate
	is quoted and locked - shown first by room_move_preview, and refused
	unless confirm_price=1 when it changes the bill. A same-type move keeps
	the locked nightly rates; a manually-priced booking keeps its amount.

	rate_mode: "destination" (the new type's rate, above), "source" (keep
	what the guest pays now; later changes of dates or meals keep the room
	price of the nights already booked, and added nights take the new type's
	rate) or "custom" (agreed_rate per night; Revenue Manager / admins only)."""
	doc = frappe.get_doc("Reservation", reservation)
	from kamra.crs import assert_property_access
	assert_property_access(doc.property)
	if doc.status not in ("Confirmed", "Checked In"):
		frappe.throw(_("Only active reservations can be moved."))
	if frappe.db.get_value("Room", new_room, "property") != doc.property:
		frappe.throw(_("Room {0} is not in this property.").format(new_room))
	old_room = doc.room
	old_type = doc.room_type
	old_amount = float(doc.amount_after_tax or 0)
	new_type = frappe.db.get_value("Room", new_room, "room_type")
	_require_price_confirmation(
		_move_price(doc, new_type, rate_mode, agreed_rate), confirm_price, doc.property)
	doc.room = new_room
	if rate_mode == "source":
		# keep what the guest pays: re-key the lock so the save keeps the rates
		doc.rate_lock_key = doc.rate_lock_key_for(doc.quote_inputs())
		if new_type != old_type:
			doc.price_kept_for = doc.sold_as_key()  # later changes keep them
	doc.save(ignore_permissions=True)
	if doc.status == "Checked In" and old_room and old_room != new_room:
		if frappe.db.get_value("Room", old_room, "housekeeping_status") == "Out of Order":
			frappe.db.set_value("Room", old_room, "occupancy_status", "Vacant")  # a broken room stays out of service
		else:
			# as at check-out, without the stay: it goes on in the other room
			from kamra.housekeeping import set_room_status
			set_room_status(old_room, "Dirty", occupancy="Vacant")
		frappe.db.set_value("Room", new_room, "occupancy_status", "Occupied")
	from kamra.payments import annul_outdated_links
	links = annul_outdated_links(doc, old_amount, refuse=True)
	from kamra.savings import log_action
	note = f"{old_room} → {new_room}"
	if new_type and new_type != old_type:
		note += f" · {old_type} → {new_type}"
	if abs(float(doc.amount_after_tax or 0) - old_amount) >= 0.01:
		note += (f" · re-priced {old_amount:,.2f} → "
		         f"{float(doc.amount_after_tax or 0):,.2f} (confirmed)")
	if rate_mode != "destination":
		note += f" · rate: {rate_mode}"
	if rate_mode == "custom":
		from kamra.webhooks import emit_rate_overridden
		emit_rate_overridden(doc.property, {
			"scope": "stay", "reservation": doc.name, "room_type": doc.room_type,
			"room": doc.room, "rate": float(agreed_rate or 0),
			"start_date": str(doc.check_in_date), "end_date": str(doc.check_out_date),
			"previous_amount": round(old_amount, 2),
			"amount_after_tax": round(float(doc.amount_after_tax or 0), 2),
			"reason": (reason or "").strip() or None})
	if (reason or "").strip():
		note += f" · {reason.strip()[:140]}"
	log_action("room_move", "Reservation", doc.name, doc.property, rationale=note)
	return {"ok": True, "room": doc.room, "room_type": doc.room_type,
	        "amount_after_tax": float(doc.amount_after_tax or 0), "link_notice": links["notice"]}


def _can_set_rate() -> bool:
	# the same people who may set room rates (set_room_rate)
	return _is_admin() or "Revenue Manager" in frappe.get_roles()


def _can_price_booking() -> bool:
	"""Who may type the price of a booking: the people who set room rates, and
	the front desk. On a new booking (night_prices), on a saved one (its nights
	or its total) and when it moves to another room. The rate card and a group's
	block rate stay with _can_set_rate. An agent working for the front desk may
	not."""
	return _can_set_rate() or ("Front Desk" in frappe.get_roles() and not agent_channel())


def _require_booking_price_right() -> None:
	if not _can_price_booking():
		frappe.throw(_("Only the front desk, a Revenue Manager or a Hotel Admin can set the price of a booking."),
		             frappe.PermissionError)


def _agreed_for_the_web(night_prices) -> bool:
	"""The nights of a web booking at a price a site app agreed for it
	(public_api._agreed_nights): the very list it handed over, while
	public_api books. Nothing a request sends can be that list."""
	from kamra.public_api import AGREED_NIGHT_PRICES
	agreed = frappe.flags.get(AGREED_NIGHT_PRICES) or []
	return bool(frappe.flags.get("kamra_public_booking")) and any(night_prices is a for a in agreed)


def _check_night_prices(property: str, room_type: str, check_in_date: str,
                        check_out_date: str, night_prices, *,
                        voucher_code: str | None = None,
                        rate_plan: str | None = None,
                        company: str | None = None, ota_total: float = 0,
                        group_booking: str | None = None) -> dict:
	"""Gate for nights a desk priced by hand ({"YYYY-MM-DD": Decimal}, empty
	when none were typed). Refuses - with the reason, never silently - a payload
	that is malformed, a caller who may not price a booking, or a booking
	whose price something else already decides: a voucher, a rate plan (its
	own or the company's negotiated one), an OTA total or a group block rate."""
	from kamra.pricing import negotiated_rate_plan, normalize_night_prices, refuse_with_night_prices
	typed = normalize_night_prices(night_prices, check_in_date, check_out_date)
	if not typed:
		return {}
	if not _agreed_for_the_web(night_prices):
		_require_booking_price_right()
	if voucher_code:
		refuse_with_night_prices(_("a voucher"))
	if rate_plan:
		refuse_with_night_prices(_("a rate plan"))
	if negotiated_rate_plan(property, company):
		refuse_with_night_prices(_("the company's negotiated rate plan"))
	if flt(ota_total) > 0:
		refuse_with_night_prices(_("an OTA total, which already sets the price"))
	from kamra.group_blocks import group_rate
	if group_rate(group_booking, room_type) > 0:
		refuse_with_night_prices(_("the group's block rate"))
	return typed


@kept_language()
def _record_night_prices(doc, typed: dict, before: dict | None = None) -> None:
	"""Leave the trail for a booking priced night by night: a comment on the
	reservation, the action log, and the rate.overridden webhook (scope night).
	`before` ({date: price it had}) is given when a saved stay is re-priced."""
	from kamra.localization import money_text
	from kamra.savings import log_action
	from kamra.webhooks import emit_rate_overridden
	def shown(amount) -> str:  # the property's own currency, as the action log shows it
		return money_text(doc.property, float(amount))
	typed_text = ", ".join(f"{d} {shown(p)}" for d, p in sorted(typed.items()))
	if before:
		changed = ", ".join(f"{d} {shown(before[d])} → {shown(p)}"
		                    for d, p in sorted(typed.items()) if d in before)
		doc.add_comment("Comment", _("Nightly prices changed: {0}. The other nights keep their price.")
		                .format(changed))
	else:
		doc.add_comment("Comment", _("Hand-set nightly prices: {0}. The other nights are at the rate card.")
		                .format(typed_text))
	log_action(
		"set_night_prices", "Reservation", doc.name, doc.property,
		rationale=(f"{'Re-priced nights' if before else 'Hand-set nightly prices'} on {doc.room_type} "
		           f"{doc.check_in_date}→{doc.check_out_date}: "
		           + ", ".join(f"{d} {money_text(doc.property, float(p))}"
		                       for d, p in sorted(typed.items()))
		           + f"; total {money_text(doc.property, doc.amount_after_tax)}"))
	emit_rate_overridden(doc.property, {
		"scope": "night", "reservation": doc.name, "room_type": doc.room_type,
		"room": doc.room, "start_date": str(doc.check_in_date),
		"end_date": str(doc.check_out_date),
		"nights": [{"date": d, "price": float(p)} for d, p in sorted(typed.items())],
		"amount_after_tax": round(float(doc.amount_after_tax or 0), 2),
		"reason": None})


def _stay_prices_blocker(res) -> str | None:
	"""Why the nights of a saved booking cannot be priced by hand (None when
	they can): what already refuses typed nights on a new booking, and the
	states a saved booking can be in. A long-stay discount or a holiday
	package is only known once the stay is quoted, so the save refuses those
	with their own reason."""
	from kamra.group_blocks import group_rate
	from kamra.pricing import negotiated_rate_plan
	if res.status not in ("Confirmed", "Checked In"):
		return _("Prices can be changed on a confirmed or in-house booking only.")
	if str(res.check_in_date) == str(res.check_out_date):
		return _("A day-use stay is priced by its time slot, not night by night.")
	if not res.get("night_rates"):
		return _("This booking has no nightly rates to change.")
	if not cint(res.get("auto_price")) and not any(
			flt(r.get("hand_price")) > 0 for r in res.night_rates):
		return _("This booking is priced as a whole (an OTA total, or an amount typed "
		         "by the desk), not night by night.")
	for found, what in (
		(res.get("voucher"), _("a voucher")),
		(res.get("rate_plan"), _("a rate plan")),
		(negotiated_rate_plan(res.property, res.get("company")),
		 _("the company's negotiated rate plan")),
		(flt(res.get("agreed_rate")) > 0, _("an agreed rate")),
		(group_rate(res.get("group_booking"), res.room_type) > 0, _("the group's block rate")),
	):
		if found:
			return _("This booking has {0}, so its nights cannot be priced one by one.").format(what)
	return None


def _night_price(res, row) -> float:
	"""What the guest pays for a locked night, in the basis the rates screen
	shows (tax and the levy inside when the property's rates include them):
	the figure the desk typed, else the locked rate put back together."""
	if flt(row.get("hand_price")) > 0:
		return flt(row.hand_price)
	from kamra.pricing import room_displayed_rate
	return float(round(room_displayed_rate(res.property, row.rate, row.gst_rate), 2))


@frappe.whitelist()
@require_perm("Reservation", "view_stays")
def stay_rates(reservation: str) -> dict:
	"""The nights of a booking for the desk's price box on the reservation
	page: what the guest pays for each night now (`price`, tax and the levy
	inside when the property's rates include them), the rate card's price for
	that date today (`rate`), whether the night is already on the bill
	(`posted`: its price is closed) and whether the desk typed it (`hand_set`).
	`editable` is false, with `why_not`, when something else sets the
	booking's price; `total` says the same of its whole total
	(set_stay_total), with the total it has now; `can_set` says whether the caller may change it
	(_can_price_booking). Not an agent tool."""
	from kamra.crs import assert_property_access
	from kamra.folio import charged_nights
	from kamra.pricing import rates_include_levy, rates_include_tax, room_rate_digits
	res = frappe.get_doc("Reservation", reservation)
	assert_property_access(res.property)
	if not _can_price_booking():
		# the page shows the box to people who may set prices only: for anyone else
		# skip the rate-card quote below, which would run on every page load
		return {"reservation": res.name, "status": res.status, "can_set": False,
		        "editable": False, "why_not": None,
		        "tax_inclusive": rates_include_tax(res.property),
		        "levy_inclusive": rates_include_levy(res.property), "nights": [],
		        "total": {"editable": False, "why_not": None, "current_amount": 0.0}}
	charged = charged_nights(res.name, room_rate_digits(res.property))
	card: dict = {}
	try:  # only a hint beside each night: the booking's own prices show without it
		from kamra.rates import rate_options
		opts = rate_options(res.property, res.room_type, str(res.check_in_date),
		                    str(res.check_out_date), adults=res.adults,
		                    children=res.billable_children(), meal_plan=res.get("meal_plan"),
		                    short_stay=cint(res.get("short_stay")))
		card = {str(n["date"]): n["rate"] for n in opts.get("nights") or []}
	except frappe.ValidationError:
		# rate card is optional chrome next to each night; keep the booking's
		# own prices when the quote refuses (closed dates, stop-sell, …)
		pass
	nights = []
	for r in sorted(res.stay_night_rows(), key=lambda x: str(x.stay_date)):
		d, price = str(r.stay_date), _night_price(res, r)
		nights.append({"date": d, "price": price, "rate": card.get(d, price),
		               "posted": d in charged, "hand_set": flt(r.get("hand_price")) > 0})
	why, total_why = _stay_prices_blocker(res), _stay_total_blocker(res)
	return {"reservation": res.name, "status": res.status,
	        "can_set": _can_price_booking(), "editable": not why, "why_not": why,
	        "tax_inclusive": rates_include_tax(res.property),
	        "levy_inclusive": rates_include_levy(res.property), "nights": nights,
	        "total": {"editable": not total_why, "why_not": total_why,
	                  "current_amount": flt(res.amount_after_tax)}}


def _price_stay_nights(res, night_prices) -> tuple[dict, dict]:
	"""Put the desk's new nightly prices on a saved booking, in memory: the
	typed nights take the typed price and every other night that is not on the
	bill yet keeps the rate it was booked at (without that the re-quote would
	give it today's rate card). Nights already on the bill are never typed -
	the property's rate-change policy holds them. A night sent at the price it
	already has is not a change and is left out; with no change at all the
	booking is not touched. Returns the changed nights and the price each had
	before."""
	from kamra.folio import charged_nights
	from kamra.pricing import normalize_night_prices, room_rate_digits
	why = _stay_prices_blocker(res)
	if why:
		frappe.throw(why, title=_("Prices cannot be changed"))
	typed = normalize_night_prices(night_prices, res.check_in_date, res.check_out_date)
	if not typed:
		frappe.throw(_("Send the nights to change as [{date, price}]."))
	charged = charged_nights(res.name, room_rate_digits(res.property))
	rows = {str(r.stay_date): r for r in res.night_rates}
	for d in sorted(typed):
		if d not in rows:
			frappe.throw(_("{0} is not a night of this booking.").format(d))
	before = {d: _night_price(res, rows[d]) for d in typed}
	typed = {d: p for d, p in typed.items() if abs(float(p) - before[d]) >= 0.005}
	before = {d: before[d] for d in typed}
	for d in sorted(typed):
		if d in charged:
			frappe.throw(_("The night of {0} is already on the bill, so its price cannot be "
			               "changed here.").format(d))
	if not typed:
		return typed, before
	res.flags.hold_nights = {d for d, r in rows.items()
	                         if d not in typed and d not in charged and flt(r.hand_price) <= 0}
	for d, price in typed.items():
		rows[d].hand_price = float(price)
	res.auto_price = 0
	return typed, before


@frappe.whitelist()
@require_perm("Reservation", "plan_stays")
@retry_lost_race
def stay_prices_preview(reservation: str, night_prices=None) -> dict:
	"""What new nightly prices ([{date, price}], the nights to change) would do
	to a booking's bill, before anything changes: the current and new totals
	and the new nightly rates, priced by the same code the save runs, plus
	what the guest has paid so far (`paid`) and what they will still owe after
	the change (`new_balance`, below zero when they are in credit; for an
	in-house guest it is the guest folio's balance at check-out, extras
	included, and null when that cannot be worked out). Nights not listed keep
	their rate. set_stay_prices wants the new total back as expected_total. Who
	may: _can_price_booking. Not an agent tool."""
	from kamra.crs import assert_property_access
	_require_booking_price_right()
	res = frappe.get_doc("Reservation", reservation)
	assert_property_access(res.property)
	typed, _before = _price_stay_nights(res, night_prices)
	out = _reprice_preview(res) if typed else _unchanged_price(res)
	out["invoiced"] = _invoiced_beyond(res, out["new_amount"])
	out["paid"], out["new_balance"] = _stay_balance_after(res, out)
	return out


@frappe.whitelist()
@require_perm("Reservation", "plan_stays")
@retry_lost_race(turn=stay_property)
def set_stay_prices(reservation: str, night_prices=None, expected_total=None) -> dict:
	"""Change the price of some nights of a confirmed or in-house booking
	([{date, price}], tax included when the property's rates include tax, as
	in create_booking). The nights listed take the typed price; every other
	night keeps the rate it was booked at. A night already on the bill cannot
	be changed here. The change is logged and commented on the booking. Call
	stay_prices_preview first, show the new total, and pass it as
	expected_total: the save is refused when the new total is not the one that
	was shown (someone else changed the booking in between), and a change in
	the total without it is refused too. Who may: _can_price_booking. Not an agent tool."""
	from kamra.crs import assert_property_access
	_require_booking_price_right()
	res = frappe.get_doc("Reservation", reservation)
	assert_property_access(res.property)
	typed, before = _price_stay_nights(res, night_prices)
	old_amount = float(res.amount_after_tax or 0)
	_require_shown_total(res.property, _reprice_preview(res) if typed else _unchanged_price(res),
	                     expected_total)
	notice = None
	if typed:  # nothing to save, comment or log when every night keeps its price
		from kamra.payments import annul_outdated_links
		res.save(ignore_permissions=True)  # the role was checked above; a Revenue Manager has no write
		notice = annul_outdated_links(res, old_amount, refuse=True)["notice"]
		_record_night_prices(res, typed, before)
	return {"ok": True, "previous_amount": old_amount,
	        "amount_after_tax": float(res.amount_after_tax or 0), "link_notice": notice}


# --- the whole total of a booking, before check-in (HR-438) -------------------


def _stay_total_blocker(res) -> str | None:
	"""Why the total of a booking cannot be set by hand (None when it can).
	Whatever set its price until now does not matter (the engine, the desk, a
	platform): what stops it is who collects the money, the bill, and the
	charges a total cannot be split around."""
	from kamra.channel_manager import canonical_channel
	from kamra.channel_payments import PLATFORM, PLATFORM_ALWAYS, VIRTUAL_CARD
	from kamra.folio import charged_nights
	from kamra.group_blocks import group_rate
	from kamra.pricing import fixed_levy_night, levy_is_percent
	if res.status not in ("Confirmed", "Pending Payment"):
		return _("The total can be changed before check-in only, on a confirmed booking or one "
		         "waiting for its payment.")
	if str(res.check_in_date) == str(res.check_out_date):
		return _("A day-use stay is priced by its time slot, not night by night.")
	rows = res.stay_night_rows()
	if not rows:
		return _("This booking has no nightly rates to change.")
	collect = res.get("ota_collect")
	if collect == PLATFORM or (res.source == "OTA" and not collect
	                           and canonical_channel(res.get("channel")) in PLATFORM_ALWAYS):
		return _("{0} collects the money of this booking, so its price can only be changed "
		         "there.").format(res.get("channel") or "OTA")
	if collect == VIRTUAL_CARD:
		return _("{0} pays this booking with a virtual card for its exact amount, so its price "
		         "can only be changed there.").format(res.get("channel") or "OTA")
	if group_rate(res.get("group_booking"), res.room_type) > 0:
		return _("This booking has the group's block rate: change the price on the group.")
	prop = frappe.get_cached_doc("Property", res.property)
	levy = (flt(prop.get("room_levy_percent")) if levy_is_percent(prop)
	        else flt(fixed_levy_night(prop, res.adults, res.billable_children(), False,
	                                  res.room_type, res.levy_free_children())))
	if levy > 0 and not cint(res.get("levy_exempt")):
		return _("This property adds a levy to the room, so a booking's total cannot be set as "
		         "a whole.")
	if flt(res.discount_amount) > 0 and (
			flt(res.get("over_capacity_charge")) > 0
			or (res.meal_plan and any(flt(r.meal_amount) for r in rows))):
		return _("This booking has a voucher and charges besides the room, so its total cannot "
		         "be set as a whole.")
	if charged_nights(res.name):
		return _("Some nights of this booking are already on the bill, so its total cannot be "
		         "changed here.")
	return None


def _typed_total(total) -> Decimal:
	"""The total the desk typed, to the cent; refused unless it is above zero."""
	try:
		value = Decimal(str(total if total is not None else "").strip())
		value = value.quantize(Decimal("0.01"), ROUND_HALF_UP) if value.is_finite() else Decimal(0)
	except InvalidOperation:
		value = Decimal(0)
	if value <= 0:
		frappe.throw(_("Enter the new total, above zero."))
	return value


def _spread_stay_total(room: Decimal, discount: Decimal, weights: list[Decimal],
                       taxes: list[Decimal], digits: int) -> list[Decimal]:
	"""Each night's rate before tax, so that the nights, less the voucher's
	discount and with each night's own tax (`taxes`, in %), add up to `room`.

	Every night keeps its share (`weights`). The rates keep the decimals the
	folio bills, so what the rounding leaves goes to the last of the nights
	with the least tax: untaxed, it takes it whole; taxed, under a cent of it
	may stay out (there are amounts that no net in cents makes)."""
	unit = Decimal(1).scaleb(-digits)
	if not sum(weights):
		weights = [Decimal(1)] * len(weights)
	whole = sum(weights)
	mean_tax = sum(w * g for w, g in zip(weights, taxes, strict=True)) / whole / 100
	net = room / (1 + mean_tax) + discount
	rates = [(w * net / whole).quantize(unit, ROUND_HALF_UP) for w in weights]
	subtotal = sum(rates)
	tax = sum(r * g / 100 for r, g in zip(rates, taxes, strict=True))
	if discount and subtotal:
		tax *= 1 - discount / subtotal
	left = room - (subtotal - discount + tax)
	k = max(i for i, g in enumerate(taxes) if g == min(taxes))
	rates[k] += (left / (1 + taxes[k] / 100)).quantize(unit, ROUND_HALF_UP)
	return rates


def _residence_quote(res, resident: str, nights: list[dict]) -> dict:
	"""The booking's nights ([{date, rate, gst_rate}]) and its amounts as the
	country pack taxes them for a guest from here ("1") or from abroad ("0")."""
	from kamra import localization as loc
	return loc.quote_residence(
		loc.pack_for(res.property), {
			"nightly": nights,
			"room_total": sum(n["rate"] for n in nights),
			"meal_total": sum(flt(r.meal_amount) for r in res.stay_night_rows())
			              if res.meal_plan else 0.0,
			"discount": flt(res.discount_amount),
			"amount_before_tax": flt(res.amount_before_tax),
			"tax_amount": flt(res.tax_amount),
			"amount_after_tax": flt(res.amount_after_tax),
		}, resident, {
			"property": res.property, "room_type": res.room_type, "company": res.get("company"),
			"check_in_date": str(res.check_in_date), "check_out_date": str(res.check_out_date)})


def _platform_total(res, rows) -> float:
	"""The total the platform sold a booking at, put back together from its
	nights: the inverse of channel_manager.split_held_night. The booking's own
	total may hold more (the tax of a guest's document declared since)."""
	from kamra.channel_payments import _room_type
	from kamra.pricing import room_gst_rate
	rt = _room_type(res.room_type)
	total = sum(flt(r.rate) * (1 + float(room_gst_rate(
		res.property, rt, Decimal(str(flt(r.rate))))) / 100) for r in rows)
	# nights kept in cents may miss it by their rounding: then it is the booking's
	if abs(flt(res.amount_after_tax) - total) <= 0.01 * len(rows):
		total = flt(res.amount_after_tax)
	return round(total, 2)


def _put_stay_total(res, total: Decimal) -> None:
	"""Set a booking's total (what the guest pays, tax included), in memory:
	its nights, their tax, what the booking page asks for and, on a platform's
	booking, the platform's total it replaces. The preview and the save both
	run it.

	What the folio bills besides the room (meals, an extra guest, the cleaning
	fee, pets) and the voucher's discount stay as they are, and the nights make
	the rest, so the bill adds up to the total."""
	from kamra import localization as loc
	from kamra.folio import stay_fees
	from kamra.localization import money_text
	from kamra.pricing import room_rate_digits

	def dec(value) -> Decimal:
		return Decimal(str(flt(value)))

	rows = sorted(res.stay_night_rows(), key=lambda r: str(r.stay_date))
	was, was_tax = dec(res.amount_after_tax), dec(res.tax_amount)
	taxes = [dec(r.gst_rate) for r in rows]
	declared = (loc.guest_residence(loc.pack_for(res.property), res.name) or {}).get("declared")
	if declared:
		# the rates the save puts on the nights, so it finds nothing to change
		quoted = _residence_quote(res, "1" if declared == "resident" else "0", [
			{"date": str(r.stay_date), "rate": flt(r.rate), "gst_rate": flt(r.gst_rate)} for r in rows])
		taxes = [dec(n.get("gst_rate")) for n in quoted["nightly"]]

	fixed_base = fixed_tax = Decimal(0)
	for row, gst in zip(rows, taxes, strict=True):
		base, tax = res._night_money(frappe._dict(
			rate=0, gst_rate=float(gst), meal_amount=row.meal_amount))
		fixed_base, fixed_tax = fixed_base + dec(base), fixed_tax + dec(tax)
	for amount, pct in stay_fees(res):
		fixed_base, fixed_tax = fixed_base + dec(amount), fixed_tax + dec(amount) * dec(pct) / 100
	room = total - fixed_base - fixed_tax
	if room <= 0:
		frappe.throw(_("The new total does not cover what this booking charges besides the "
		               "room ({0}).").format(money_text(res.property, float(fixed_base + fixed_tax))))

	discount = dec(res.discount_amount)
	rates = _spread_stay_total(room, discount, [dec(r.rate) for r in rows], taxes,
	                           room_rate_digits(res.property))
	if res.source == "OTA" and res.get("ota_ref") and not flt(res.get("ota_replaced_total")):
		res.ota_replaced_total = _platform_total(res, rows)
	res.set("night_rates", [{
		"stay_date": row.stay_date, "rate": float(rate), "gst_rate": float(gst),
		"meal_amount": row.meal_amount, "demand_premium_pct": row.demand_premium_pct,
		"hand_price": 0} for row, rate, gst in zip(rows, rates, taxes, strict=True)])
	res.auto_price = 0
	res.rate_lock_key = None
	res.price_kept_for = None
	before_tax = (sum(rates) - discount + fixed_base).quantize(Decimal("0.01"), ROUND_HALF_UP)
	res.amount_after_tax = float(total)
	res.amount_before_tax = float(before_tax)
	res.tax_amount = float(total - before_tax)
	advance = _advance_with_total(res, was, was_tax)
	if advance is not None:
		res.advance_due = advance


def _advance_with_total(res, was, was_tax) -> float | None:
	"""What the booking page asks for once the booking's total is another than
	`was` (with `was_tax` inside): the same share of it. One that covered the
	total but for its tax asked for all of it, before the guest's document added
	that tax. None when the booking page asked for nothing."""
	from kamra.pricing import advance_amount
	was, was_tax, due, total = (Decimal(str(x or 0)) for x in (
		was, was_tax, res.get("advance_due"), res.amount_after_tax))
	if res.source != "Website" or not res.get("payment_policy") or due <= 0 or was <= 0:
		return None
	whole = due >= was - was_tax - Decimal("0.005")
	return advance_amount(res.property, float(total if whole else due * total / was))


def _paid_before_arrival(res) -> float:
	"""What the guest has paid on a booking that has not checked in. Read with
	the booking locked, advance_paid holds a payment posted while this request
	waited for the lock; the folio, read from its snapshot, may not."""
	return round(max(_paid_on_stay(res), flt(res.get("advance_paid"))), 2)


def _check_stay_total(res, total) -> Decimal:
	"""The total a booking may take, or the reason it may not: what
	stay_total_preview and set_stay_total both refuse."""
	from kamra.localization import money_text
	why = _stay_total_blocker(res)
	if why:
		frappe.throw(why, title=_("Prices cannot be changed"))
	value, paid = _typed_total(total), _paid_before_arrival(res)
	if float(value) < paid - 0.005:
		frappe.throw(_("The guest has already paid {0}: the new total cannot be lower. Give the "
		               "difference back first.").format(money_text(res.property, paid)))
	return value


def _same_total(res, total: Decimal) -> bool:
	return abs(float(total) - flt(res.amount_after_tax)) < 0.005


def _open_stay_links(reservation: str) -> list[dict]:
	"""The links a guest can still pay for this booking's own bill (its guest
	folios, never a group's master folio)."""
	from kamra.payments import RECORD
	folios = frappe.get_all("Folio", filters={"reservation": reservation, "folio_type": "Guest"},
	                        pluck="name")
	if not folios:
		return []
	return [{"link_id": r.link_id, "amount": flt(r.amount), "currency": r.currency}
	        for r in frappe.get_all(RECORD, filters={"folio": ("in", folios), "state": "Open"},
	                                fields=["link_id", "amount", "currency"],
	                                order_by="creation asc")]


@frappe.whitelist()
@require_perm("Reservation", "plan_stays")
@retry_lost_race
def stay_total_preview(reservation: str, total=None) -> dict:
	"""What a new total (`total`, what the guest pays, tax included) would do to
	a booking that has not checked in, before anything changes: the current and
	new totals, what is paid and still to pay, the tax inside the new total, the
	nights it is split into, the open payment links the save annuls, what the
	guest declared about their document or residence (null where nobody asks)
	and, when nothing was declared, the total it would become for a guest from
	here (`total_if_home`, null when it would not change). Nothing is written
	and no gateway is asked. set_stay_total wants `current_amount` back as
	seen_total. Who may: _can_price_booking. Not an agent tool."""
	from kamra import localization as loc
	from kamra.crs import assert_property_access
	_require_booking_price_right()
	res = frappe.get_doc("Reservation", reservation)
	assert_property_access(res.property)
	value = _check_stay_total(res, total)
	current = flt(res.amount_after_tax)
	changes = not _same_total(res, value)
	if changes:
		_put_stay_total(res, value)
	new = flt(res.amount_after_tax)
	invoiced = _invoiced_beyond(res, new)
	paid, balance = _stay_balance_after(res, {"new_amount": new})
	paid = max(paid, _paid_before_arrival(res))
	nights = [{"date": str(r.stay_date), "rate": flt(r.rate), "gst_rate": flt(r.gst_rate)}
	          for r in sorted(res.stay_night_rows(), key=lambda r: str(r.stay_date))]
	said = loc.guest_residence(loc.pack_for(res.property), res.name)
	if_home = None
	if said and not said.get("declared") and said.get("country") in (None, "", said.get("home_country")):
		if_home = flt(_residence_quote(res, "1", nights).get("amount_after_tax"))
		if if_home - new <= 0.01:
			if_home = None
	# a booking that never had its breakdown (a platform's total) has it all in its total
	before_tax = flt(res.amount_before_tax) or new - flt(res.tax_amount)
	return {
		"current_amount": current, "new_amount": new, "difference": round(new - current, 2),
		"needs_confirmation": changes, "paid": paid,
		"new_balance": balance, "invoiced": invoiced,
		"amount_before_tax": round(before_tax, 2), "tax_amount": round(flt(res.tax_amount), 2),
		"nights": [{"date": n["date"], "rate": n["rate"], "tax_rate": n["gst_rate"]} for n in nights],
		"links": _open_stay_links(res.name),
		"residence": {k: said.get(k) for k in ("declared", "basis", "home_country")} if said else None,
		"total_if_home": if_home,
		"channel": (res.get("channel") or "OTA") if res.source == "OTA" else None,
	}


@frappe.whitelist(methods=["POST"])
@require_perm("Reservation", "plan_stays")
@retry_lost_race(turn=stay_property)
def set_stay_total(reservation: str, total=None, seen_total=None, reason: str | None = None) -> dict:
	"""Set what the guest pays for a booking that has not checked in (`total`,
	tax included), whoever priced it: the desk, the booking page or a platform
	whose guest pays the hotel. The nights, their tax, the deposit asked for and
	the bill follow it, and an open payment link is annulled. The guest is told
	nothing, and the platform's own price does not change. Call
	stay_total_preview first and pass its current_amount as `seen_total`: the
	save is refused when the booking's total is another by then. The change is
	logged and commented on the booking, with the reason. Who may:
	_can_price_booking. Not an agent tool."""
	from kamra.crs import assert_property_access
	from kamra.kamra.doctype.reservation.reservation import lock_property_for_inventory
	from kamra.localization import money_text
	from kamra.payments import LinkAlreadyPaid, annul_link
	_require_booking_price_right()
	property = frappe.db.get_value("Reservation", reservation, "property")
	assert_property_access(property)
	# the property before the booking, as a platform's change takes them
	lock_property_for_inventory(property)
	res = frappe.get_doc("Reservation", reservation, for_update=True)
	value = _check_stay_total(res, total)
	was = flt(res.amount_after_tax)
	_require_seen_total(property, was, seen_total)
	if _same_total(res, value):
		return {"ok": True, "previous_amount": was, "amount_after_tax": was, "annulled": [],
		        "deposit": _desk_deposit_state(res)}
	_put_stay_total(res, value)
	res.save(ignore_permissions=True)  # the role was checked above; a Revenue Manager has no write
	if abs(flt(res.amount_after_tax) - float(value)) >= 0.005:
		frappe.throw(_("The new total could not be saved as {0}. Nothing was changed.").format(
			money_text(property, float(value))))
	# last, because the gateway cannot be rolled back: a save that is refused must
	# not leave the guest without a link, and a link that was paid undoes the save
	annulled = []
	for link in _open_stay_links(res.name):
		try:
			annul_link(link["link_id"], outdated=True)
		except LinkAlreadyPaid:
			frappe.clear_last_message()  # the gateway's words: this request has its own
			frappe.throw(_("The link of {0} was already paid: the price was not changed. Wait for "
			               "the payment to show on the booking and look at it again.").format(
				money_text(property, link["amount"])), exc=LinkAlreadyPaid)
		annulled.append(link["amount"])
	_record_stay_total(res, was, (reason or "").strip()[:140] or None, annulled)
	return {"ok": True, "previous_amount": was, "amount_after_tax": flt(res.amount_after_tax),
	        "annulled": annulled, "deposit": _desk_deposit_state(res)}


def _require_seen_total(property: str, current: float, seen_total) -> None:
	"""A total is replaced only by someone who saw it: refused when the booking
	has another one by now, or when none was sent."""
	from kamra.localization import money_text
	if seen_total in (None, ""):
		frappe.throw(_("Send the total you were shown (seen_total)."),
		             exc=PriceConfirmationRequired, title=_("Confirm the new price"))
	if abs(flt(seen_total) - current) >= 0.01:
		frappe.throw(
			_("This booking's total is {0} now, not the {1} you were shown. Look at it again "
			  "and save.").format(money_text(property, current), money_text(property, flt(seen_total))),
			exc=PriceConfirmationRequired, title=_("Confirm the new price"))


@kept_language()
def _record_stay_total(res, was: float, reason: str | None, annulled: list[float]) -> None:
	"""The trail of a total set by hand: a comment on the booking, the action
	log and the rate.overridden webhook (scope stay)."""
	from kamra.localization import money_text
	from kamra.savings import log_action
	from kamra.webhooks import emit_rate_overridden

	def shown(amount) -> str:
		return money_text(res.property, amount)

	total = flt(res.amount_after_tax)
	res.add_comment("Comment", " ".join([
		_("Total changed from {0} to {1}.").format(shown(was), shown(total)),
		*(_("Payment link of {0} annulled.").format(shown(a)) for a in annulled),
		*([_("Reason: {0}").format(reason)] if reason else [])]))
	log_action("set_stay_total", "Reservation", res.name, res.property,
	           rationale=f"Total {shown(was)} → {shown(total)}"
	                     + "".join(f" · link {shown(a)} annulled" for a in annulled)
	                     + (f" · {reason}" if reason else ""))
	emit_rate_overridden(res.property, {
		"scope": "stay", "reservation": res.name, "room_type": res.room_type, "room": res.room,
		"start_date": str(res.check_in_date), "end_date": str(res.check_out_date),
		"previous_amount": round(was, 2), "amount_after_tax": round(total, 2), "reason": reason})


def _unchanged_price(res) -> dict:
	"""The preview of a request that changes no night's price."""
	current = float(res.amount_after_tax or 0)
	return {"current_amount": current, "new_amount": current, "difference": 0.0,
	        "auto_price": bool(res.get("auto_price")), "reprices": False,
	        "needs_confirmation": False, "nights": []}


def _require_shown_total(property: str, preview: dict, expected_total) -> None:
	"""A re-priced stay is saved against the total the user was shown: refused
	when the new total is not that figure, or when it changes and no figure was
	sent."""
	from kamra.localization import money_text
	if expected_total in (None, ""):
		if preview["needs_confirmation"]:
			frappe.throw(
				_("This change re-prices the stay from {0} to {1}. Show the guest the new "
				  "total, then save it with expected_total.").format(
					money_text(property, preview["current_amount"]),
					money_text(property, preview["new_amount"])),
				exc=PriceConfirmationRequired, title=_("Confirm the new price"))
	elif abs(flt(expected_total) - preview["new_amount"]) >= 0.01:
		frappe.throw(
			_("The new total is {0}, not the {1} you were shown. The booking may have "
			  "changed in the meantime: look at the new price and save again.").format(
				money_text(property, preview["new_amount"]),
				money_text(property, flt(expected_total))),
			exc=PriceConfirmationRequired, title=_("Confirm the new price"))


def _require_quoted_total(doc, expected_total) -> None:
	"""A booking just inserted costs what the desk was shown: refused otherwise, and
	the request that fails takes the booking with it. Nothing on the way here
	commits."""
	if expected_total is None or abs(flt(doc.amount_after_tax) - doc._money_digits(flt(expected_total))) < 0.05:
		return  # both in the money's decimals: a few cents of rounding never turn a booking away
	from kamra.localization import money_text
	frappe.throw(
		_("The price changed while you were making this booking: it is now {0}, not {1}. "
		  "Check it and confirm again.").format(
			money_text(doc.property, flt(doc.amount_after_tax)),
			money_text(doc.property, flt(expected_total))),
		exc=PriceConfirmationRequired, title=_("Confirm the new price"))


def _paid_on_stay(res, folio=None) -> float:
	"""What the guest has paid on their own bill, or ahead while there is none."""
	folio = folio or _guest_folio_sums([res.name]).get(res.name)
	return float(folio.paid) if folio else float(res.get("advance_paid") or 0)


def _stay_balance_after(res, preview: dict) -> tuple[float, float | None]:
	"""What the guest has paid on a stay, and what they will still owe once its
	new prices are saved (below zero: in credit).

	An in-house stay's bill is its guest folio, so the second figure is that
	folio as it will stand at check-out at the new prices: the extras already on
	it are in, so is any credit the save posts for a billed night, and nights
	billed to a company or group folio are not. The remaining nights are posted
	inside a savepoint that is rolled back (None when that fails). Before arrival it
	is what the booking's page will say with the new total (_stay_balance): not what a
	company on credit, or whoever else, pays of it. `res` carries the new prices and is
	changed in memory only."""
	folio = _guest_folio_sums([res.name]).get(res.name)
	paid = _paid_on_stay(res, folio)
	from kamra.checkout import _NoTrace
	if not (folio and res.status == "Checked In"):
		from kamra.channel_payments import _with_held
		with _NoTrace("kamra_new_total"):
			frappe.db.set_value("Reservation", res.name, "amount_after_tax", preview["new_amount"], update_modified=False)
			m = _stay_balance(res.name)
			outside = _with_outside_money(res.name, m)
			held = _with_held({res.name: m})[res.name] if res.get("group_booking") and not outside else {}
			more = _group_over_outside(res, m) if not outside else 0.0
		# as its page says it: also what its platform took of the guest, or kept (84C), and in a group its part of what came
		# in; with something to give back of the group's, all it paid
		if not sum(flt(x) for _f, x in held.get("over") or []) > 0.005:
			paid = flt(m["paid"])
		over = min(0.0, flt(m["total"]) - flt(m["paid"]) - flt(m.get("covered")))
		if "over" in held:  # its group's bill, or main room, pays it: what goes back, as its page says it (73C)
			over = min(over, -sum(flt(x) for _f, x in held["over"]))
		return outside or (round(paid + more, 2), round((flt(m["due"]) or over) - more, 2))
	if preview["reprices"]:  # put the nights the save would lock on the doc
		q = res.requote()
		rows = res.quote_night_rows(q)
		hold = res.hold_charged_nights(rows, quote=q)
		res.flags.rate_change_lines = hold["lines"]
		res.discount_amount = hold["discount"]
		res.set("night_rates", rows)
	before = _checkout_projection([res.name]).get(res.name)
	with _NoTrace("kamra_new_total"):  # a bill is worth its booking's total to the cent (folio._recalculate): the new one
		frappe.db.set_value("Reservation", res.name, "amount_after_tax", preview["new_amount"], update_modified=False)
		after = _checkout_projection([res.name], docs={res.name: res}).get(res.name)
		# the last of its group to leave: what the group's bill lacks at the new price, which its page asks too (78C)
		bill = flt(_stay_balance(res.name).get("group_part")) if res.get("group_booking") else 0.0
	if before and after:
		m, more = _stay_balance(res.name), flt(after.due) - flt(before.due)
		was, lacks = flt(m.get("group_part")), max(0.0, bill)
		m = {**m, "total": flt(m["total"]) + more + lacks - max(0.0, was), "due": flt(m["due"]) + more + bill - was,
		     **({"group_part": bill} if bill != was else {})}
		if bill != was and (was < 0 or bill < 0):
			m["group_over"] = max(0.0, -bill)
		if outside := _with_outside_money(res.name, m):
			return outside
		if over := _group_over_outside(res, m):
			return round(paid + over, 2), round(flt(after.due) + lacks - over, 2)
		return round(paid, 2), round(flt(after.due) + lacks, 2)
	return round(paid, 2), round(float(after.due), 2) if after else None


def _invoiced_beyond(res, new: float) -> str | None:
	"""The invoice an app issued of the money it took for a stay outside Kamra's bills (`invoiced`, hook
	kamra_paid_outside_bills_of), as a text, when a lower price (`new`, the stay's total, not saved yet) leaves
	the stay under it: the price box says so before it is saved, and refuses nothing (73C). In a group, also when
	its rooms' invoices are together for more than they all cost then. None otherwise."""
	from kamra.reservation_state import paid_outside_bills_of

	less = flt(frappe.db.get_value("Reservation", res.name, "amount_after_tax")) - flt(new)
	if less <= 0.005:
		return None
	rooms = frappe.get_all("Reservation", filters={"group_booking": res.group_booking}, pluck="name") \
		if res.get("group_booking") else []
	got = {n: o["invoiced"] for n, o in paid_outside_bills_of([res.name, *rooms]).items() if o.get("invoiced")}
	if not got:
		return None
	from kamra.folio import extras_on_bills
	from kamra.group_money import position_in_the_end
	# in house, the nights its group's bill pays are not on the room's own bill: what it was sold at
	covered = [n for n, r in position_in_the_end(res.group_booking).covered.items()
	           if r.status in ("Checked In", "Checked Out")] if rooms else []
	sold = {r.name: flt(r.amount_after_tax) for r in frappe.get_all(
		"Reservation", filters={"name": ("in", covered)}, fields=["name", "amount_after_tax"])} if covered else {}
	extras = extras_on_bills(covered)
	for names in ([res.name], rooms):
		if not (mine := [got[n] for n in names if n in got]):
			continue
		# their extras in, as the invoice has them
		costs = sum(sold[n] + extras.get(n, 0.0) if n in sold else flt(m.get("total"))
		            for n, m in _stay_balances(names, exact=True).items()) - less
		if costs < sum(flt(x["amount"]) - flt(x.get("slack")) for x in mine) - 0.005:
			return mine[0]["text"]
	return None


def _with_outside_money(reservation: str, m: dict) -> tuple[float, float] | None:
	"""_stay_balance_after's two figures for a stay with money taken outside Kamra's bills
	(Caja Mayor), counted as the booking's page counts it (paid_outside_shown); None for one
	with none. Without it the box said nothing was paid and the whole new total was left."""
	from kamra.channel_payments import paid_outside_shown
	shown = paid_outside_shown({reservation: m}, here=True)[reservation]
	outside = shown.get("outside") or {}
	# more: what its group's money paid of others and no longer has (77B), on its bill already or not (78C)
	if not outside and flt(shown["due"]) <= flt(m["due"]) + 0.005 and flt(shown["paid"]) <= flt(m["paid"]) + 0.005:
		return None
	over = flt((outside.get("over") or {}).get("amount"))
	if over and frappe.db.get_value("Reservation", reservation, "group_booking"):
		if flt(outside.get("amount")) <= 0.005:
			return None  # none of it pays this room: _group_over_outside
		over = over if flt(shown["due"]) <= 0.005 else 0.0  # what this room still owes, apart from what its group has over
	return round(flt(shown["paid"]) + over, 2), round(flt(shown["due"]) - over, 2)


def _group_over_outside(res, m: dict) -> float:
	"""What the rooms of a stay's group leave over outside Kamra's bills (Caja Mayor) at this stay's `m` (an
	_stay_balances row at its new price), when none of that money pays the stay itself and it owes nothing (74A)."""
	if not res.get("group_booking") or flt(m.get("due")) > 0.005:
		return 0.0
	from kamra.channel_payments import paid_outside_shown
	outside = paid_outside_shown({res.name: m}, here=True)[res.name].get("outside") or {}
	return flt((outside.get("over") or {}).get("amount")) if flt(outside.get("amount")) <= 0.005 else 0.0


def _move_price(res, new_type: str | None, rate_mode: str,
                agreed_rate: float | None) -> dict:
	"""Price preview for a room move. Leaves res holding the move's price
	inputs (room type, agreed rate) for the save that follows."""
	if rate_mode not in ("destination", "source", "custom"):
		frappe.throw(_("Unknown rate option: {0}").format(rate_mode))
	changes = {} if not new_type or new_type == res.room_type else {"room_type": new_type}
	# a move to another price ends an earlier "Keep current price"
	if rate_mode == "custom" or (changes and rate_mode == "destination"):
		res.price_kept_for = None
	if rate_mode == "source":
		pv = _reprice_preview(res, **changes)
		pv.update(new_amount=pv["current_amount"], difference=0.0,
		          needs_confirmation=False, reprices=False)
		return pv
	if rate_mode == "custom":
		_require_booking_price_right()
		if float(agreed_rate or 0) <= 0:
			frappe.throw(_("Enter the new nightly rate."))
		if not res.get("auto_price"):
			frappe.throw(_("This booking is priced by hand; change its amount instead."))
		changes["agreed_rate"] = float(agreed_rate)
	else:
		changes["agreed_rate"] = 0  # the destination's own rate card
	return _reprice_preview(res, **changes)


class PriceConfirmationRequired(frappe.ValidationError):
	"""An amendment would change what the guest pays; the caller has to see
	the new price (the *_preview endpoint) and pass confirm_price=1."""


class EarlyArrival(frappe.ValidationError):
	"""check_in on a stay booked to arrive after today; the caller passes
	early_arrival=1 to move the arrival to today and bill the extra nights."""


def _reprice_preview(res, **changes) -> dict:
	"""What saving these changes would do to the bill - priced by the same
	code the save runs (Reservation.requote), the booking itself left out of
	the house's occupancy. Nothing is written.

	A booking priced by hand as a whole (auto_price off: an OTA total,
	a typed amount) keeps that price for its nights; new dates add or take off
	the nights that changed (Reservation.whole_price_change). One whose price
	inputs do not change keeps its locked nightly rates."""
	current = float(res.amount_after_tax or 0)
	old_key = res.get("rate_lock_key")
	was_in, was_out = res.check_in_date, res.check_out_date
	for k, v in changes.items():
		res.set(k, v)
	out = {"current_amount": current, "new_amount": current,
	       "difference": 0.0, "auto_price": bool(res.get("auto_price")),
	       "reprices": False, "needs_confirmation": False, "nights": []}
	# a stay with hand-set nights is re-priced around them (the save does it
	# in Reservation.keep_hand_set_nights)
	hand = any(flt(r.get("hand_price")) > 0 for r in res.get("night_rates") or [])
	if not res.room_type:
		return out
	if not res.get("auto_price") and not hand:
		change = res.whole_price_change(was_in, was_out)
		if change:
			new = res.whole_price_total(change)
			out.update({
				"new_amount": new, "difference": round(new - current, 3),
				"reprices": True, "needs_confirmation": abs(new - current) >= 0.01,
				"nights": [{"date": str(r.stay_date), "rate": r.rate,
				            "demand_premium_pct": r.demand_premium_pct}
				           for r in change["nights"]],
			})
		return out
	inputs = res.quote_inputs()
	if res.get("night_rates") and old_key == res.rate_lock_key_for(inputs):
		return out  # same stay, same locked rates
	q = res.requote()
	# the same nights the save locks: charged nights held by the policy
	rows = res.quote_night_rows(q)
	hold = res.hold_charged_nights(rows, quote=q)
	# to the cent as the save puts it (apply_quote): half a cent goes up in both
	new = round(float(res.held_totals(q, hold)[2] if hold["base"] or hold["tax"]
	                  else res._money_digits(q["amount_after_tax"])), 2)
	out.update({
		"new_amount": new,
		"difference": round(new - current, 2),
		"reprices": True,
		"needs_confirmation": abs(new - current) >= 0.01,
		"nights": [{"date": str(r["stay_date"]), "rate": r["rate"],
		            "demand_premium_pct": r["demand_premium_pct"]}
		           for r in rows],
	})
	if hold["nights"]:
		out["charged_nights"] = _charged_nights_summary(hold)
	return out


def _early_arrival_preview(doc) -> dict:
	"""Move an early arrival to today on the doc and price it: nights it was
	booked for keep their booked rate and the added nights take today's
	quote (_keep_booked_nights)."""
	from kamra.checkin import early_arrival_to
	target = early_arrival_to(doc)
	if not target:
		frappe.throw(_("This booking is not arriving early."))
	if str(doc.check_out_date) == str(doc.check_in_date):
		frappe.throw(_("A day-use booking can't arrive early; change its date first."))
	_keep_booked_nights(doc, target, doc.check_out_date)
	return _reprice_preview(doc, check_in_date=target)


def _early_arrival_owes(doc) -> dict:
	"""What the check-in's summary says of an early arrival at its new price, not at the booked one: what is still to pay
	(`balance_due`), the platform's virtual card's part of it (`card_due`) and the tax added without the photo of the
	document (`photo_missing_tax`). `doc` carries the new arrival (_early_arrival_preview); it is priced as its save would,
	written in a trial that is undone, and read by what the check-in reads."""
	from frappe.utils import date_diff

	from kamra import localization as loc
	from kamra.checkin import _billing
	from kamra.checkout import _NoTrace
	doc._doc_before_save = frappe.get_doc("Reservation", doc.name)
	doc.nights = date_diff(doc.check_out_date, doc.check_in_date)
	doc.keep_hand_set_nights()
	doc.split_held_nights_again()
	doc.follow_new_dates()
	doc.apply_pricing()
	doc.tax_extra_guests()
	with _NoTrace("kamra_early_arrival"):
		doc.set_name_in_children()
		doc.db_update()
		doc.update_children()
		bill = _billing(frappe.get_doc("Reservation", doc.name))
		residence = loc.guest_residence(loc.pack_for(doc.property), doc.name) or {}
	return {"balance_due": bill["balance_due"], "card_due": bill["card_due"],
	        "photo_missing_tax": residence.get("photo_missing_tax")}


def _keep_booked_nights(doc, check_in, check_out) -> None:
	"""New dates on a booking: the nights it already had keep the price they were
	sold at, and the added ones take today's. What is priced on the whole stay
	re-quotes every night: an Amount or Absolute rate plan, a holiday package, a
	long-stay discount the new length gains or loses."""
	from frappe.utils import date_diff

	from kamra.pricing import active_holiday_package, long_stay_rule
	plan = doc.rate_plan and frappe.db.get_value("Rate Plan", doc.rate_plan, "modifier_type")
	package = not flt(doc.get("agreed_rate")) and any(
		active_holiday_package(doc.property, ci, co, doc.room_type)
		for ci, co in ((doc.check_in_date, doc.check_out_date), (check_in, check_out)))
	was, now = ((long_stay_rule(doc.property, doc.room_type, date_diff(co, ci)) or {}).get("name")
	            for ci, co in ((doc.check_in_date, doc.check_out_date), (check_in, check_out)))
	if plan in (None, "", "Percent") and not package and (was == now or flt(doc.get("agreed_rate"))):
		doc.flags.keep_booked_nights = True


def _charged_nights_summary(hold: dict) -> dict:
	"""What a rate change does to the nights already on the folio, for a
	preview: the policy, each night touched, what stays above the new price
	(kept nights - the desk may give it back as an allowance) and the
	credit lines Kamra posts (tax included)."""
	lines = hold["lines"]
	return {
		"policy": hold["policy"],
		"nights": hold["nights"],
		"kept_difference": round(hold["base"] + hold["tax"], 2),
		"credit_total": round(sum(
			l["amount"] * (1 + l["gst_rate"] / 100) for l in lines), 2),
	}


def _require_price_confirmation(preview: dict, confirm_price, property: str | None = None) -> None:
	if preview["needs_confirmation"] and not cint(confirm_price):
		from kamra.localization import money_text
		frappe.throw(
			_("This change re-prices the stay from {0} to {1}. Show the guest "
			  "the new price, then confirm it (confirm_price=1).").format(
				money_text(property, preview["current_amount"]),
				money_text(property, preview["new_amount"])),
			exc=PriceConfirmationRequired, title=_("Confirm the new price"))


@frappe.whitelist()
@require_perm("Reservation", "handle_stays")
def room_move_preview(reservation: str, new_room: str,
                      rate_mode: str = "destination",
                      agreed_rate: float | None = None):
	"""What a move would do to the bill before the desk confirms it: a
	same-type swap keeps the price (and the locked nightly rates); an
	upgrade / downgrade on an auto-priced booking is re-quoted at the new
	type's rate by the pricing engine, and move_reservation then needs
	confirm_price=1."""
	res = frappe.get_doc("Reservation", reservation)
	from kamra.crs import assert_property_access
	assert_property_access(res.property)
	new_type = frappe.db.get_value("Room", new_room, "room_type")
	same_type = new_type == res.room_type
	pv = _move_price(res, new_type, rate_mode, agreed_rate)
	return {
		"same_type": same_type,
		"new_room_type": new_type,
		"new_room_type_name": frappe.db.get_value(
			"Room Type", new_type, "room_type_name") if new_type else None,
		"current_amount": pv["current_amount"],
		"new_amount": pv["new_amount"],
		"difference": pv["difference"],
		"needs_confirmation": pv["needs_confirmation"],
		"nights": pv["nights"],
		"auto_price": pv["auto_price"],
		"in_house": res.status == "Checked In",
		"can_set_rate": _can_price_booking(),
	}


@frappe.whitelist()
@require_perm("Reservation", "handle_stays")
def movable_rooms(reservation: str, check_in_date: str | None = None,
                  check_out_date: str | None = None, early_arrival: int = 0):
	"""Every room the booking could move into - across ALL room types, so the
	front desk can upgrade (Standard -> Suite) as well as swap same-type. Each
	room is flagged free/occupied for the dates and carries its type name; the
	booking's current type is listed first. early_arrival=1, at the check-in of a
	stay booked to arrive later: free from today, as check_in(early_arrival=1)
	needs it, not from the date it was booked for."""
	res = frappe.get_doc("Reservation", reservation)
	from kamra.checkin import early_arrival_to
	ci = check_in_date or (cint(early_arrival) and early_arrival_to(res)) or res.check_in_date
	co = check_out_date or res.check_out_date
	if check_in_date or check_out_date:
		assert_stay_length(ci, co)
	from kamra.crs import assert_property_access
	assert_property_access(res.property)
	rooms = frappe.get_all(
		"Room", filters={"property": res.property},
		fields=["name", "room_number", "room_type", "floor",
		        "housekeeping_status"], order_by="room_number")
	# availability is computed per type; union the free rooms across every type
	types = {r.room_type for r in rooms}
	free = set()
	for rt in types:
		free |= {r.name for r in _available_rooms_raw(res.property, rt, ci, co)}
	if getdate(ci) <= getdate(nowdate()):
		# a guest still checked in holds the room until they check out,
		# whatever their departure date says (as available_rooms ready_now)
		free -= in_house_rooms(res.property)
	type_name = {
		t: (frappe.db.get_value("Room Type", t, "room_type_name") or t)
		for t in types
	}
	out = [
		{"name": r.name, "room_number": r.room_number,
		 "room_type": r.room_type, "floor": r.floor,
		 "housekeeping_status": r.housekeeping_status,
		 "current": r.name == res.room,
		 "room_type_name": type_name.get(r.room_type, r.room_type),
		 # the guest's own current room counts as available to them
		 "free": r.name in free or r.name == res.room,
		 "same_type": r.room_type == res.room_type}
		for r in rooms
	]
	# current type first, then the rest - so a same-type swap is the default and
	# upgrades/downgrades follow
	out.sort(key=lambda r: (not r["same_type"], r["room_type_name"], r["room_number"]))
	return out


@frappe.whitelist()
@require_perm("Reservation", "handle_stays")
def amend_stay_preview(reservation: str, check_in_date: str, check_out_date: str,
                       early_arrival: int = 0, same_room: int = 0):
	"""What new dates would do to the bill, before anything changes: the
	current and new totals and the new nightly rates. The nights the booking
	already had keep their price; the added ones are priced from today's rules. amend_stay needs confirm_price=1 when the total
	changes. For a stay in house, `charged_nights` says what the property's
	rate-change policy does to nights already on the folio: kept at their
	charged rate (kept_difference is what the desk may give back as an
	allowance) or credited (credit_total, posted by Kamra).

	same_room=1: the stay will take the new dates in the room it has, so a room
	another booking or a block has on them is refused here, as amend_stay would:
	the desk never agrees a price for nights the stay cannot have. Without it
	only the price is given: who arrives early may still be put in another room.

	early_arrival=1 previews check_in(early_arrival=1) instead: the arrival
	moves to today and the passed dates are not used. `owes` then says what the
	stay owes at that price (_early_arrival_owes)."""
	doc = frappe.get_doc("Reservation", reservation)
	from kamra.crs import assert_property_access
	assert_property_access(doc.property)
	if cint(early_arrival):
		out = _early_arrival_preview(doc)
		return {**out, "owes": _early_arrival_owes(doc)}
	assert_stay_length(check_in_date, check_out_date)
	from kamra.channel_payments import keep_platform_nights
	keep_platform_nights(doc, check_in_date, check_out_date)
	_keep_booked_nights(doc, check_in_date, check_out_date)
	out = _reprice_preview(doc, check_in_date=check_in_date,
	                       check_out_date=check_out_date)
	if cint(same_room):
		# the stay as it is saved, for blocked_by: the nights it already has are its own, also under a block. Set after the price
		doc._doc_before_save = frappe.get_doc("Reservation", reservation)
		doc.validate_no_overlap(lock=False)
	# what was paid and what the new dates leave to pay, as the boxes of a new price say it (74A)
	out["paid"], out["new_balance"] = _stay_balance_after(doc, out)
	return out


@frappe.whitelist()
@require_perm("Reservation", "handle_stays")
@retry_lost_race(turn=stay_property)
def amend_stay(reservation: str, check_in_date: str, check_out_date: str,
               confirm_price: int = 0):
	"""Extend / shorten a stay; the overlap guard validates the new window.

	An auto-priced stay is re-quoted for its new dates: the nights it already
	had keep their price (_keep_booked_nights). A stay priced as a whole (an OTA total, a typed amount)
	keeps that price: a night it gains is added at that day's rate and a
	night it gives up comes off. Either way that changes what the guest pays,
	so call amend_stay_preview first, show the new price, and pass
	confirm_price=1; without it a change in the total is refused. Nights
	already charged are never re-priced in place: the property's rate-change
	policy keeps them or credits them (Reservation.hold_charged_nights)."""
	doc = frappe.get_doc("Reservation", reservation)
	from kamra.crs import assert_property_access
	assert_property_access(doc.property)
	assert_stay_length(check_in_date, check_out_date)
	return _amend_dates(doc, check_in_date, check_out_date, confirm_price, links="refuse")


def _amend_dates(doc, check_in_date: str, check_out_date: str,
                 confirm_price: int = 0, note: str = "", links: str = "tell",
                 leaving: bool = False) -> dict:
	"""amend_stay's writer, for callers that already checked access (the
	early check-out shortens a stay through it). `links`: what happens when an
	open payment link for another amount cannot be annulled - "refuse" undoes
	the change, "tell" keeps it and tells the desk, "later" leaves the links to
	the caller (payments.annul_outdated_links). `leaving`: the early check-out,
	which worked out itself what a platform collected (keep_platform_nights)."""
	if doc.status not in AMENDABLE_STATUSES:
		frappe.throw(_("Only active reservations can be amended."))
	if not leaving:
		from kamra.channel_payments import keep_platform_nights
		keep_platform_nights(doc, check_in_date, check_out_date)
	old = f"{doc.check_in_date}→{doc.check_out_date}"
	old_amount = float(doc.amount_after_tax or 0)
	_keep_booked_nights(doc, check_in_date, check_out_date)
	_require_price_confirmation(
		_reprice_preview(doc, check_in_date=check_in_date,
		                 check_out_date=check_out_date), confirm_price, doc.property)
	doc.save(ignore_permissions=True)
	# nights billed ahead (Advance bill, or tonight's by the audit) the stay no
	# longer has: they are not slept, and an early departure's charge stands for
	# them as the policy says (checkout.apply_early_departure)
	from kamra.folio import void_stay_lines
	from kamra.group_money import settle
	void_stay_lines(doc.name, "Early departure: night not stayed" if leaving else "Night no longer in the stay",
	                outside=(str(check_in_date), str(check_out_date)))
	settle(doc.get("group_booking"))
	if not leaving:  # the early check-out still has its charge to put on the bill
		from kamra.channel_payments import follow_card
		follow_card(doc.name)
	from kamra.savings import log_action
	log_action("amend_stay", "Reservation", doc.name, doc.property,
	           rationale=f"{old} → {check_in_date}→{check_out_date}; "
	                     f"total {old_amount:,.2f} → "
	                     f"{float(doc.amount_after_tax or 0):,.2f}"
	                     + (" (new price confirmed)" if cint(confirm_price) else "")
	                     + (f"; {note}" if note else ""))
	notice = None
	if links != "later":
		from kamra.payments import annul_outdated_links
		notice = annul_outdated_links(doc, old_amount, refuse=links == "refuse")["notice"]
	return {"ok": True, "nights": doc.nights,
	        "previous_amount": old_amount,
	        "amount_after_tax": doc.amount_after_tax, "link_notice": notice}


@frappe.whitelist(methods=["POST"])
@require_perm("Reservation", "handle_stays")
@retry_lost_race(turn=stay_property)
def set_levy_exempt(reservation: str, exempt: int, reason: str = "", dry_run: int = 0):
	"""Mark an existing stay exempt from the room levy (city tax), or lift it,
	after booking. The stay is re-quoted without / with the levy, and the levy
	lines already on the bill follow: marking it exempt voids each posted levy
	line (a reversal line with the reason, as any void), lifting it posts the
	levy on the nights billed without it. A reason is required and goes on
	the record. Voiding posted lines needs the right to correct charges, and
	is refused when a line sits on an invoiced folio (post an allowance
	there). dry_run=1 only lists the posted lines."""
	doc = frappe.get_doc("Reservation", reservation)
	from kamra.crs import assert_property_access
	assert_property_access(doc.property)
	if doc.status not in ("Confirmed", "Checked In"):
		frappe.throw(_("Only an active stay can be made exempt or liable."))
	want = 1 if cint(exempt) else 0
	if cint(doc.get("levy_exempt")) == want:
		return {"ok": True, "changed": False}
	from kamra.folio import post_missing_levy, posted_levy_lines, void_charge
	lines = posted_levy_lines(doc.name) if want else []
	if cint(dry_run):
		return {"ok": True, "changed": False, "levy_lines": lines}
	if not (reason or "").strip():
		frappe.throw(_("A change of exemption needs a reason. It goes on the record."))
	if lines:
		if not frappe.has_permission("Folio", "correct_charges"):
			frappe.throw(_("Taking the levy off nights already billed needs the right "
			               "to correct charges."), frappe.PermissionError)
		if any(r.status == "Closed" for r in lines):
			frappe.throw(_("A levy line is on an invoiced folio. Post an allowance "
			               "there, or cancel the invoice first."))
	for r in lines:
		void_charge(r.folio, r.row, f"City tax exemption: {reason.strip()}")
	doc.levy_exempt = want
	posted = 0 if want else post_missing_levy(doc)
	doc.save(ignore_permissions=True)
	from kamra.savings import log_action
	log_action("set_levy_exempt", "Reservation", doc.name, doc.property,
	           rationale=f"{'Exempt from' if want else 'Liable for'} the room levy: "
	                     f"{reason.strip()}; {len(lines)} line(s) voided, {posted} posted")
	return {"ok": True, "changed": True, "voided": len(lines), "posted": posted,
	        "amount_after_tax": doc.amount_after_tax}


@frappe.whitelist(methods=["POST"])
@require_perm("Folio", "correct_charges")
@retry_lost_race(turn=stay_property)
def correct_charged_nights(reservation: str, reason: str | None = None,
                           pin: str | None = None,
                           supervisor: str | None = None, dry_run: int = 0):
	"""Correct the rate of nights already charged, for a hotel that fixed a
	wrong tariff: each charged night whose rate differs from today's quote
	is reversed and posted again at that rate (both lines dated the business
	date, the night named in the description, each taxed at its own rate);
	nights still to come take the rate directly. Posted lines are never
	edited. Only when the property's rate-change policy is Correct
	back-dated rates; needs a reason and the PIN of the Finance / Hotel
	Admin user approving it (supervisor, default the caller). dry_run=1
	lists the nights without changing anything, and none (no error) where
	a correction does not apply. Not an agent tool."""
	doc = frappe.get_doc("Reservation", reservation)
	from kamra.crs import assert_property_access
	assert_property_access(doc.property)
	from kamra.settings import get_setting
	refused = None
	if get_setting(doc.property, "charged_night_rate_change") != "Correct back-dated rates":
		refused = _("Correcting charged nights is off. Choose Correct back-dated "
		            "rates under Settings, Stay policies, Rate changes in house.")
	elif not doc.get("auto_price") or not doc.room_type:
		refused = _("This stay is priced by hand; its rates are not re-quoted.")
	elif doc.status not in ("Checked In", "Checked Out"):
		refused = _("Only a stay with charged nights can be corrected.")
	if refused:
		# the folio asks dry_run on every opening: a stay with nothing to
		# correct is an empty list, not an error left on the network
		if cint(dry_run):
			return {"nights": [], "lines": 0,
			        "current_amount": float(doc.amount_after_tax or 0)}
		frappe.throw(refused)
	q = doc.requote()
	hold = doc.hold_charged_nights(doc.quote_night_rows(q), correct=True, quote=q)
	corrected = [n for n in hold["nights"] if n["action"] == "corrected"]
	summary = {"nights": corrected, "lines": len(hold["lines"]),
	           "current_amount": float(doc.amount_after_tax or 0)}
	if cint(dry_run):
		return summary
	if not corrected:
		frappe.throw(_("Every charged night already has the current rate."))
	if not (reason or "").strip():
		frappe.throw(_("A correction needs a reason. It goes on the record."))
	from kamra.authz import verify_supervisor
	approver = verify_supervisor(doc.property, supervisor or frappe.session.user, pin)
	# a folio correction: the approver must also hold Folio "correct_charges"
	# (defaults Finance, Hotel Admin), whatever else a site lets approve
	if not frappe.has_permission("Folio", "correct_charges", user=approver,
	                             ignore_share_permissions=True):
		frappe.throw(_("{0} cannot approve this. A rate correction needs a "
		               "Finance or Hotel Admin user.").format(approver),
		             frappe.PermissionError)
	doc.flags.correct_charged_nights = True
	doc.rate_lock_key = None  # re-quote, so the save runs the correction
	# Finance has no write on Reservation; the gate is this endpoint
	doc.save(ignore_permissions=True)
	from kamra.savings import log_action
	log_action("correct_charged_nights", "Reservation", doc.name, doc.property,
	           rationale=f"{reason.strip()}; approved by {approver}; "
	                     + ", ".join(f"{n['date']} {n['charged']:,.2f} to {n['new']:,.2f}"
	                                 for n in corrected)
	                     + f"; total {summary['current_amount']:,.2f} to "
	                       f"{float(doc.amount_after_tax or 0):,.2f}")
	return {**summary, "ok": True, "amount_after_tax": doc.amount_after_tax}


@frappe.whitelist(methods=["POST"])
@require_perm("Reservation", "handle_stays")
@retry_lost_race(turn=stay_property)
def set_late_arrival(reservation: str, late_arrival: int = 1,
                     eta: str | None = None):
	"""Flag (or unflag) a confirmed arrival as arriving late, optionally with
	the ETA the guest gave. With the property's late-arrival protection on,
	the night audit holds a flagged arrival as Due In instead of marking it
	a no-show; the next audit decides."""
	doc = frappe.get_doc("Reservation", reservation)
	from kamra.crs import assert_property_access
	assert_property_access(doc.property)
	if doc.status != "Confirmed":
		frappe.throw(_("Only an arrival that has not checked in can be flagged late."))
	values = {"late_arrival": 1 if cint(late_arrival) else 0}
	if eta is not None:
		values["eta"] = (eta or "").strip()[:60] or None
	frappe.db.set_value("Reservation", doc.name, values)
	from kamra.savings import log_action
	log_action("late_arrival", "Reservation", doc.name, doc.property,
	           rationale=(f"{doc.name} flagged late arrival"
	                      if values["late_arrival"] else
	                      f"{doc.name} late-arrival flag cleared")
	                     + (f" · ETA {values['eta']}" if values.get("eta") else ""))
	return {"ok": True, **values}


@frappe.whitelist()
@require_perm("Rate Plan", "quote")
def booking_options(property: str):
	"""Everything the booking form needs to render its dropdowns."""
	from kamra.business_date import hotel_today
	from kamra.channel_manager import channel_commission_pcts
	from kamra.channel_payments import PLATFORM_ALWAYS
	from kamra.pricing import active_vouchers
	return {
		"today": hotel_today(property, nowdate()),  # the first night on sale
		"room_types": frappe.get_all(
			"Room Type", filters={"property": property, "disabled": 0},
			fields=["name", "room_type_code", "room_type_name", "base_price",
			        "adults_capacity", "children_capacity", "max_total_occupants",
			        "room_category", "max_extra_beds", "bed_type"],
			# cheapest first; name breaks ties so the dialog default is stable (#549)
			order_by="base_price asc, room_type_name asc",
		),
		"meal_plans": frappe.get_all(
			"Meal Plan", filters={"property": property, "disabled": 0},
			fields=["name", "code", "label", "price_per_adult", "is_default"],
			order_by="price_per_adult asc",
		),
		"rate_plans": frappe.get_all(
			"Rate Plan", filters={"property": property, "disabled": 0},
			fields=["name", "rate_plan_name", "code", "is_default"],
		),
		"companies": frappe.get_all(
			"Corporate Account", filters={"disabled": 0},
			fields=["name", "company_name", "negotiated_rate_plan"],
		),
		"travel_agents": frappe.get_all(
			"Travel Agent", filters={"disabled": 0},
			fields=["name", "agent_name", "commission_pct"],
			order_by="agent_name asc",
		),
		"experiences": frappe.get_all(
			"Experience", filters={"property": property, "disabled": 0},
			fields=["name", "experience_name", "category", "price",
			        "gst_rate"],
			order_by="price asc",
		),
		"property": _booking_property_policy(property),
		"ota_channels": _ota_channels(property),
		# the sites that take the guest's money themselves: at the desk only the rest is owed
		"platform_collects": list(PLATFORM_ALWAYS),
		"ota_commission": channel_commission_pcts(),
		"vouchers": active_vouchers(property),
		# who may type a night's price on the booking screen (night_prices)
		"can_set_rate": _can_price_booking(),
	}


def _refuse_taken_ota_ref(property: str, ota_ref: str | None,
                          group_booking: str | None = None) -> None:
	"""One OTA reference books once. The rooms of one multi-room booking
	share it (same group booking); any other booking with it is refused."""
	if not ota_ref:
		return
	from kamra.kamra.doctype.reservation.reservation import lock_property_for_inventory
	lock_property_for_inventory(property)
	rows = frappe.db.sql(
		"""SELECT name, group_booking FROM `tabReservation`
		   WHERE property = %s AND ota_ref = %s AND status != 'Cancelled'
		   FOR UPDATE""",
		(property, ota_ref), as_dict=True)
	for r in rows:
		if not group_booking or r.group_booking != group_booking:
			frappe.throw(" ".join((
				_("OTA booking {0} is already reservation {1}.").format(ota_ref, r.name),
				_("For another room of the same booking, use the reference {0}.").format(
					_next_room_ref(property, ota_ref)))))


def _next_room_ref(property: str, ota_ref: str) -> str:
	"""The reference for one more room of a platform's booking: <ref>-1, <ref>-2…,
	as its sale names them when it comes in (channel_manager._by_hand)."""
	first, _dash, number = ota_ref.rpartition("-")
	base = first if number.isdigit() and frappe.db.exists(
		"Reservation", {"property": property, "ota_ref": first}) else ota_ref
	n = 1
	while frappe.db.exists("Reservation", {
			"property": property, "ota_ref": f"{base}-{n}", "status": ("!=", "Cancelled")}):
		n += 1
	return f"{base}-{n}"


def _ota_channels(property: str) -> list[str]:
	"""The common OTAs, then any other site this property has booked through."""
	from kamra.channel_manager import OTA_CHANNELS
	used = frappe.get_all("Reservation", filters={
		"property": property, "source": "OTA", "channel": ["is", "set"]},
		pluck="channel", distinct=True, limit=50)
	return OTA_CHANNELS + sorted({c for c in used if c not in OTA_CHANNELS})


def _booking_property_policy(property: str) -> dict:
	"""Property policy fields for the booking dialog — never null strings."""
	prop = frappe.db.get_value(
		"Property", property,
		["sell_message", "free_cancel_days", "cancellation_fee",
		 "no_show_charge", "deposit_pct", "country", "pets_allowed",
		 "pet_charge", "pet_charge_basis", "checkin_time", "checkout_time",
		 "room_levy_basis", "room_levy_percent", "room_levy_amount", "room_levy_label"],
		as_dict=True,
	) or {}
	# the desk can exempt one stay from the levy (city tax) when there is one
	fixed = (prop.pop("room_levy_basis", None) or "Percent of room rate") != "Percent of room rate"
	levy = prop.pop("room_levy_amount", 0) if fixed else prop.get("room_levy_percent")
	prop.pop("room_levy_percent", None)
	prop["has_levy"] = int(float(levy or 0) > 0)
	prop["room_levy_label"] = prop.get("room_levy_label") or "Room levy"
	# the property's standard times: the booking dialog offers them as the
	# arrival and departure time of an overnight stay
	prop["checkin_time"] = str(prop.get("checkin_time") or "14:00")[:5]
	prop["checkout_time"] = str(prop.get("checkout_time") or "11:00")[:5]
	prop["pets_allowed"] = int(prop.get("pets_allowed") or 0)
	prop["pet_charge"] = float(prop.get("pet_charge") or 0)
	prop["pet_charge_basis"] = prop.get("pet_charge_basis") or "Per stay"
	prop["cancellation_fee"] = prop.get("cancellation_fee") or "None"
	prop["no_show_charge"] = prop.get("no_show_charge") or "None"
	prop["free_cancel_days"] = int(prop.get("free_cancel_days") or 0)
	prop["deposit_pct"] = float(prop.get("deposit_pct") or 0)
	prop["sell_message"] = prop.get("sell_message") or ""
	# a hotel that sells no hourly stays hides the Day use choice
	from kamra.settings import get_setting
	prop["offer_day_use"] = 1 if get_setting(property, "offer_day_use") else 0
	# drives the dial-code prefix on guest phone inputs; no country leaves it unset
	from kamra.localization import default_country
	prop["country"] = prop.get("country") or default_country()
	return prop


@frappe.whitelist()
@require_perm("Rate Plan", "quote")
def get_quote(property: str, room_type: str, check_in_date: str,
              check_out_date: str, adults: int = 2, children: int = 0,
              meal_plan: str | None = None, rate_plan: str | None = None,
              voucher_code: str | None = None,
              over_capacity_charge: float = 0, pets: int = 0,
              company: str | None = None,
              check_in_time: str | None = None,
              check_out_time: str | None = None,
              night_prices=None, levy_exempt: int = 0, tax_resident=None,
              short_stay: int = 0, booked_via: str | None = None,
              arriving: int = 0, guest: str | None = None):
	"""Price a stay. With a company and no rate plan, the company's
	negotiated plan applies - the same plan create_booking stores.
	check_in_time / check_out_time price an hourly or block day-use plan.

	night_prices ([{date, price}], see _can_price_booking)
	prices those nights at the typed figure - tax included when the
	property's rates include tax - and the rest at the rate card. A voucher,
	rate plan, long-stay discount or holiday package with typed nights is
	refused.

	short_stay=1: the desk books fewer nights than the minimum (D-HR-202), so no
	minimum refuses the stay nor changes its price; not for an agent. The answer's
	`minimum_nights` is what the dates ask for (pricing.stay_minimum).

	booked_via: the site a stay keyed in from an OTA was sold on, as in
	create_booking: it is priced for its own party, as it is saved, whatever
	smaller rooms are free.

	tax_resident ("1" / "0"): where the guest lives, where the country
	taxes by it (kamra.localization.quote_residence). arriving=1: a walk-in,
	whose check-in comes right after, priced as walk_in saves it
	(pricing.arriving_now); with `guest`, the profile it is booked
	under (none: a new one), the answer says what that check-in will add for want
	of the document's photo, where the country does so (`photo_missing_tax`)."""
	from kamra.booking_refs import (resolve_meal_plan, resolve_rate_plan,
	                                resolve_room_type)
	from kamra.pricing import arriving_now, quote, stay_minimum

	assert_stay_length(check_in_date, check_out_date)
	# agents name things the way staff do ("Deluxe", "breakfast"); resolve
	# to IDs at this property or refuse with the valid options
	room_type = resolve_room_type(property, room_type)
	meal_plan = resolve_meal_plan(property, meal_plan)
	rate_plan = resolve_rate_plan(property, rate_plan)
	typed = _check_night_prices(
		property, room_type, check_in_date, check_out_date, night_prices,
		voucher_code=voucher_code, rate_plan=rate_plan, company=company)
	with arriving_now(property, check_in_date, arriving):
		q = quote(property, room_type, check_in_date, check_out_date,
		          int(adults), int(children), meal_plan or None,
		          rate_plan or None, voucher_code or None,
		          over_capacity_charge=float(over_capacity_charge or 0),
		          pets=int(pets or 0), company=company or None,
		          check_in_time=check_in_time or None,
		          check_out_time=check_out_time or None,
		          night_prices=[{"date": d, "price": str(p)} for d, p in typed.items()],
		          levy_exempt=bool(int(levy_exempt or 0)),
		          short_stay=bool(cint(short_stay)) and not agent_channel(),
		          smaller_room_rule=not (booked_via or "").strip())
	if isinstance(q, dict):
		q["minimum_nights"] = stay_minimum(
			property, room_type, rate_plan or None, check_in_date, check_out_date, company or None)
		q["cancellation"] = cancellation_outlook(
			property, room_type, check_in_date, check_out_date, rate_plan or None)
		from kamra import localization as loc
		from kamra.authz import can_see_guest
		q = loc.quote_residence(loc.pack_for(property), q, tax_resident, {
			"property": property, "room_type": room_type,
			"check_in_date": check_in_date, "check_out_date": check_out_date,
			"company": company or None, "guest": guest or None,
			# nothing about a profile this user cannot see
			"arriving": bool(cint(arriving)) and (not guest or can_see_guest(guest))})
	return q


def _fee_label(basis: str) -> str:
	"""'First Night' -> 'the first night'; '50% of stay' -> '50% of the stay'."""
	if "%" in basis:
		return basis.replace("of stay", "of the stay")
	return f"the {basis.lower()}"


def cancellation_outlook(property: str, room_type: str, check_in_date: str,
                         check_out_date: str, rate_plan: str | None = None) -> dict:
	"""The cancellation terms a quote can promise, decided by the same rules
	cancellation_preview applies when someone actually cancels (season,
	tiers, then the single free window) - evaluated from today, so a window
	that has already closed is never offered as a future date.

	free_now: cancelling today costs nothing. free_until: the last date that
	is still free (None while free_now means free right up to arrival).
	`rate_plan`: the plan the stay is quoted on; a non-refundable one
	(kamra.non_refundable) is never free, as non-refundable dates
	(`non_refundable_rate` True)."""
	from frappe.utils import add_days, date_diff

	from kamra.pricing import stay_season_rules

	days_now = date_diff(check_in_date, nowdate())
	rules = stay_season_rules(property, check_in_date, check_out_date,
	                          room_type)
	nr_plan = (frappe.db.get_value("Rate Plan", rate_plan, ["non_refundable", "rate_plan_name"], as_dict=True)
	           if rate_plan else None)
	by_plan = bool(nr_plan and cint(nr_plan.non_refundable))
	if rules["non_refundable"] or by_plan:
		return {"free_now": False, "free_until": None,
		        "fee_basis": "100% of stay",
		        "fee_label": _fee_label("100% of stay"),
		        "non_refundable_season": rules["season"]
		        or (by_plan and (nr_plan.rate_plan_name or rate_plan))
		        or "Non-refundable dates",
		        "non_refundable_rate": by_plan}

	def charge(d: int) -> tuple[bool, str]:
		"""(charged?, basis) for a cancellation d days before arrival -
		the branch _cancellation_terms takes."""
		tier = cancellation_tier_for(property, d)
		if tier:
			return tier["charge_pct"] > 0, f"{tier['charge_pct']:g}% of stay"
		policy = frappe.db.get_value(
			"Property", property, ["free_cancel_days", "cancellation_fee"],
			as_dict=True)
		basis = policy.cancellation_fee or "None"
		inside = d < int(policy.free_cancel_days or 0)
		return inside and basis != "None", basis

	charged_now, basis_now = charge(days_now)
	if charged_now:
		return {"free_now": False, "free_until": None,
		        "fee_basis": basis_now, "fee_label": _fee_label(basis_now),
		        "non_refundable_season": None}

	# free today: walk towards arrival to the first day that costs. Charges
	# only change where a tier band starts or where the free window ends,
	# so those are the only days worth asking about.
	free_days = int(frappe.db.get_value(
		"Property", property, "free_cancel_days") or 0)
	tiers = frappe.get_all(
		"Cancellation Tier",
		filters={"parenttype": "Property", "parentfield": "cancellation_tiers",
		         "parent": property},
		pluck="days_before")
	edges = {int(t or 0) - 1 for t in tiers} | {free_days - 1, -1}
	for d in sorted((e for e in edges if e < days_now), reverse=True):
		charged, basis = charge(d)
		if charged:
			last_free = add_days(check_in_date, -(d + 1))
			return {"free_now": True, "free_until": str(last_free),
			        "fee_basis": basis, "fee_label": _fee_label(basis),
			        "non_refundable_season": None}
	return {"free_now": True, "free_until": None, "fee_basis": "None",
	        "fee_label": "", "non_refundable_season": None}


def _phone_for(raw: str | None, property: str | None) -> str:
	"""A phone read with the property's country (kamra.phone): E.164, or as
	typed when it can't be read. Blank stays blank."""
	from kamra import phone as phone_mod
	return phone_mod.for_property(raw, property)[0]


def _typed_email(email: str | None) -> str | None:
	"""The one email address the desk typed for the guest, or None when blank.
	A mistyped one is refused: the payment link and the confirmation go there."""
	from frappe.utils import validate_email_address
	email = (email or "").strip()
	if not email:
		return None
	if "," in email or (validate_email_address(email) or "").casefold() != email.casefold():
		frappe.throw(_("Enter a valid email address."))
	return email


def _keep_guest_email(guest: str, email: str | None, only_if_empty: bool = False) -> None:
	"""The email typed on a booking, on the profile it books under (HR-435). The
	desk's replaces another one (it had it in front); only_if_empty (an agent)
	never does. Blank leaves the profile alone, and so does a blacklisted
	profile nobody overrode: that booking is refused. The desk may write here
	what it may open (authz.assert_guest_access), as at check-in."""
	if not email:
		return
	stored, listed = frappe.db.get_value("Guest", guest, ["email", "blacklisted"])
	if stored == email or (stored and only_if_empty):
		return
	if listed and frappe.flags.kamra_blacklist_override != guest:
		return
	from kamra.authz import assert_guest_access
	assert_guest_access(guest)
	doc = frappe.get_doc("Guest", guest)
	doc.email = email
	doc.save(ignore_permissions=True)


def _find_or_create_guest(guest_name: str, phone: str | None,
                          property: str | None = None, where: str = "a booking",
                          email: str | None = None):
	# read with the property's country (#468). A local number is stored as
	# E.164; one already written with + is kept as written. A number that
	# can't be read is kept as typed and flagged - never refused.
	from kamra import phone as phone_mod
	typed = (phone or "").strip()
	phone, problem = phone_mod.for_property(typed, property)
	if phone:
		# a profile saved before numbers were normalised, or stored as
		# E.164, still matches a spaced or local writing of the same number
		existing = frappe.db.get_value("Guest", {"phone": phone_mod.matching(typed, property)})
		if existing:
			return existing
	parts = guest_name.strip().split(" ", 1)
	# the likely nationality follows the property's country, not India's
	from kamra.localization import likely_nationality, pack_for
	nationality = likely_nationality(pack_for(property)) if property else None
	guest = frappe.get_doc({
		"doctype": "Guest",
		"first_name": parts[0],
		"last_name": parts[1] if len(parts) > 1 else "",
		"phone": phone or None,
		"email": email or None,
		"nationality": nationality or None,
	}).insert(ignore_permissions=True)
	phone_mod.flag(problem, "Guest", guest.name, property, where)
	return guest.name


def _guest_for_row(guest_name: str, phone: str | None, property: str | None = None,
                   email: str | None = None) -> str:
	"""The guest for one name typed on a rooming list. A shared phone (one
	number for a family or an office) never replaces the typed name: the
	existing guest is used only when the name matches too. `email` is for a
	profile made here; an existing one keeps its own (_keep_guest_email)."""
	from kamra import phone as phone_mod
	typed = (phone or "").strip()
	phone = phone_mod.for_property(typed, property)[0]
	if phone:
		found = phone_mod.matching(typed, property)
		same = frappe.db.get_value(
			"Guest", {"phone": found, "full_name": guest_name.strip()}, "name")
		if same:
			return same
		if frappe.db.exists("Guest", {"phone": found}):
			parts = guest_name.strip().split(" ", 1)
			from kamra.localization import likely_nationality, pack_for
			nationality = likely_nationality(pack_for(property)) if property else None
			return frappe.get_doc({
				"doctype": "Guest", "first_name": parts[0],
				"last_name": parts[1] if len(parts) > 1 else "",
				"phone": phone, "email": email or None,
				"nationality": nationality or None,
			}).insert(ignore_permissions=True).name
	return _find_or_create_guest(guest_name, phone, property, email=email)


def _blacklisted_by_phone(phone: str | None, property: str | None = None) -> list:
	"""The blacklisted profiles a typed number belongs to, oldest first."""
	if not (phone or "").strip():
		return []
	from kamra import phone as phone_mod
	return frappe.get_all(
		"Guest", filters={"phone": phone_mod.matching(phone, property), "blacklisted": 1},
		fields=["name", "full_name"], order_by="creation asc")


def _guest_for_booking(guest_name: str, phone: str | None, property: str,
                       override_reason: str | None = None,
                       email: str | None = None) -> str:
	"""The profile a typed name and number book under. A blacklisted number
	still meets its blacklist: without an override the listed profile comes
	back and the caller refuses it. With a Hotel Admin's reason the person is
	booked under the name typed; the listed profile is used only when the name
	is theirs."""
	listed = _blacklisted_by_phone(phone, property)
	if not listed:
		return _guest_for_row(guest_name, phone, property, email)
	typed = (guest_name or "").strip().casefold()
	theirs = next((g.name for g in listed if (g.full_name or "").strip().casefold() == typed), None)
	if theirs:
		return theirs
	if not (override_reason or "").strip():
		return listed[0].name
	_blacklist_gate(listed[0].name, property, override_reason)  # Hotel Admin only; logged
	return _guest_for_row(guest_name, phone, property, email)


def _blacklist_gate(guest: str, property: str, override_reason: str | None):
	"""A blacklisted guest is refused unless a Hotel Admin confirms with a
	reason. The override is scoped to this guest for this request only and
	is logged; Reservation.validate_blacklist still refuses everyone else."""
	flagged, reason = frappe.db.get_value(
		"Guest", guest, ["blacklisted", "blacklist_reason"]) or (0, None)
	if not flagged:
		return
	override_reason = (override_reason or "").strip()
	if not override_reason:
		return  # validate_blacklist refuses with the standing reason
	if not _is_admin():
		frappe.throw(_("Only a Hotel Admin can book a blacklisted guest."),
		             frappe.PermissionError)
	frappe.flags.kamra_blacklist_override = guest
	# Front Desk can read this hotel's activity feed. If the listed profile
	# has only stayed elsewhere, keep their standing reason out of the log —
	# same rule as the refusal text when the desk cannot see the guest.
	stays = set(frappe.get_all("Reservation", filters={"guest": guest},
	                           pluck="property", distinct=True))
	standing = reason if (not stays or property in stays) else None
	from kamra.savings import log_action
	log_action(
		action_type="blacklist_override",
		reference_doctype="Guest",
		reference_name=guest,
		property=property,
		rationale=(
			f"Booked despite blacklist ({standing}): {override_reason}"
			if standing else
			f"Booked despite blacklist: {override_reason}"
		),
	)


# How long an identical agent booking counts as a retry of the first one.
from kamra.reservation_state import AGENT_DUPLICATE_WINDOW_MINUTES  # noqa: E402


def agent_channel() -> str | None:
	"""The channel of the agent tool call running now ("MCP" from the MCP
	registry, "Chat" from the in-app copilot), or None for a human caller.

	frappe.flags.kamra_agent_call holds the channel name; a bare True (an
	older caller) still counts as an agent call, logged as "API"."""
	flag = getattr(frappe.flags, "kamra_agent_call", None)
	if not flag:
		return None
	return flag if isinstance(flag, str) else "API"


def _booking_result(doc) -> dict:
	"""create_booking's response for a reservation document."""
	return {
		"reservation": doc.name,
		"room": doc.room,
		"guest": doc.guest,
		"amount_after_tax": doc.amount_after_tax,
		"discount": doc.discount_amount,
		"status": doc.status,
	}


def _booking_replay(reservation: str) -> dict:
	"""create_booking's response for a booking that already exists."""
	out = _booking_result(frappe.get_doc("Reservation", reservation))
	out["idempotent_replay"] = 1
	return out


def _collapse(value) -> str:
	"""Trimmed, inner whitespace collapsed - how two spellings of one name
	are compared."""
	return " ".join(str(value or "").split())


def _assert_key_matches(reservation: str, key: str, room_type: str,
                        check_in_date: str, check_out_date: str, *,
                        guest: str | None, guest_name: str | None,
                        phone: str | None) -> None:
	"""An idempotency_key replays only the booking it was first used for.
	The same key on a different stay or guest is a caller bug: refuse it
	rather than hand back someone else's reservation as a success."""
	r = frappe.db.get_value(
		"Reservation", reservation,
		["room_type", "check_in_date", "check_out_date", "guest", "guest_name",
		 "property"],
		as_dict=True)
	same_stay = (r.room_type == room_type
	             and getdate(r.check_in_date) == getdate(check_in_date)
	             and getdate(r.check_out_date) == getdate(check_out_date))
	if guest:
		same_guest = r.guest == guest
	else:
		# the stored name comes from the guest profile; a phone match covers
		# a profile found by phone under a different spelling. Compare the
		# canonical number: storage keeps a leading + as written and stores
		# a local number as E.164.
		from kamra import phone as phone_mod
		stored = frappe.db.get_value("Guest", r.guest, "phone") if r.guest else None
		region = phone_mod.region_for(r.property)
		same_guest = (
			_collapse(r.guest_name).casefold() == _collapse(guest_name).casefold()
			or bool(phone and str(phone).strip() and stored and
			        phone_mod.canonical(stored, region)
			        == phone_mod.canonical(phone, region)))
	if not (same_stay and same_guest):
		frappe.throw(
			_("This idempotency_key ({0}) was already used for a different "
			  "booking ({1}: {2}, {3} to {4}, {5}). Use a new key for a new "
			  "booking.").format(key, reservation, r.room_type,
			                     r.check_in_date, r.check_out_date,
			                     r.guest_name or r.guest),
			title=_("Idempotency key already used"))


def _recent_agent_duplicate(property: str, room_type: str, check_in_date: str,
                            check_out_date: str, *, guest: str | None,
                            guest_name: str | None, phone: str | None,
                            meal_plan: str | None, rate_plan: str | None,
                            adults: int, children: int,
                            waitlist: int = 0) -> str | None:
	"""A reservation identical to this one (same guest, property, room type,
	dates, meal plan, rate plan and party size) created within the duplicate
	window - or None. Only live stays count (a waitlist call matches only
	Waitlist stays): an Inquiry or a cancelled booking is not a retry.

	The guest is matched by profile when given, else by phone, else by the
	name (trimmed, whitespace collapsed; the column collation ignores case):
	without a phone every call creates a new guest profile, so the profile
	alone can't catch a retry."""
	from frappe.utils import add_to_date

	since = add_to_date(now_datetime(), minutes=-AGENT_DUPLICATE_WINDOW_MINUTES)
	conds = ["r.property = %(property)s", "r.room_type = %(room_type)s",
	         "r.check_in_date = %(ci)s", "r.check_out_date = %(co)s",
	         "r.creation >= %(since)s",
	         "IFNULL(r.meal_plan, '') = %(meal_plan)s",
	         "IFNULL(r.rate_plan, '') = %(rate_plan)s",
	         "r.adults = %(adults)s", "r.children = %(children)s"]
	values = {"property": property, "room_type": room_type,
	          "ci": getdate(check_in_date), "co": getdate(check_out_date),
	          "since": since, "meal_plan": meal_plan or "",
	          "rate_plan": rate_plan or "", "adults": int(adults or 0),
	          "children": int(children or 0)}
	if waitlist:
		conds.append("r.status = 'Waitlist'")
	else:
		conds.append("r.status IN %(live)s")
		values["live"] = LIVE_STATUSES
	if guest:
		conds.append("r.guest = %(guest)s")
		values["guest"] = guest
	elif phone and str(phone).strip():
		# storage keeps a leading + as written and stores a local number as
		# E.164, so a retry matches every form of that number
		from kamra import phone as phone_mod
		conds.append("g.phone IN %(phones)s")
		values["phones"] = tuple(phone_mod.matching(phone, property)[1])
	elif _collapse(guest_name):
		conds.append(
			"REGEXP_REPLACE(TRIM(r.guest_name), '[[:space:]]+', ' ') = %(gname)s")
		values["gname"] = _collapse(guest_name)
	else:
		return None
	rows = frappe.db.sql(  # nosemgrep: frappe-sql-format-injection -- conds holds only fixed SQL fragments written above; every value is bound through `values`
		f"""SELECT r.name FROM `tabReservation` r
		JOIN `tabGuest` g ON g.name = r.guest
		WHERE {' AND '.join(conds)}
		ORDER BY r.creation DESC LIMIT 1""",
		values,
	)
	return rows[0][0] if rows else None


def _stay_slot(check_in_date, check_out_date, t_in=None, t_out=None):
	"""Normalise a booking's planned times to HH:MM:SS (or None). A day-use
	slot must end after it starts - the room is only the guest's for those
	hours."""
	def norm(v):
		if not v:
			return None
		parts = str(v).strip().split(":")
		try:
			h, m = int(parts[0]), int(parts[1] if len(parts) > 1 else 0)
		except ValueError:
			frappe.throw(_("Times are HH:MM, e.g. 10:00."))
		if not (0 <= h <= 23 and 0 <= m <= 59):
			frappe.throw(_("Times are HH:MM, e.g. 10:00."))
		return f"{h:02d}:{m:02d}:00"
	t_in, t_out = norm(t_in), norm(t_out)
	if str(check_in_date) == str(check_out_date) and t_in and t_out \
			and t_out <= t_in:
		frappe.throw(_("A day-use slot must end after it starts."))
	return t_in, t_out


# Who books at the desk and pays later: the desk itself and the AI agent.
# A walk-in pays at the counter, a platform or a company pays on its own
# terms, a group with a block of rooms bills the group.
DESK_HOLD_SOURCES = ("Manual", "Phone", "AI Agent")


def _desk_booking_waits_for_payment(property: str, *, status, waitlist, source,
                                    via, company, group_booking) -> bool:
	"""Whether this desk booking starts in Pending Payment, the way an online one
	does: on a property with hold_unpaid_desk_bookings on, for a booking the desk
	takes for the guest to pay later, of one room or several. Its time
	(_desk_hold_minutes) counts from when its payment link is sent
	(payments.link_sent); until then it is not released, and the desk is reminded
	(kamra.link_watch)."""
	if status or int(waitlist or 0) or via or company:
		return False
	if group_booking and frappe.db.exists("Group Room Block", {"parent": group_booking}):
		return False
	if source not in DESK_HOLD_SOURCES:
		return False
	from kamra.settings import get_setting
	return bool(get_setting(property, "hold_unpaid_desk_bookings"))


def _desk_hold_minutes(property: str) -> int | None:
	"""How long a booking waits for its payment once its link is sent: the property's
	desk_hold_minutes, or what an online one waits (Property.hold_minutes)
	when that is 0."""
	from kamra.settings import get_setting
	return cint(get_setting(property, "desk_hold_minutes")) or \
		frappe.get_cached_value("Property", property, "hold_minutes")


def _desk_terms_ask_now(property: str, room_type: str, check_in_date,
                        check_out_date, rate_plan: str | None) -> bool:
	"""Whether the desk's payment terms (_deposit_terms) ask for money at
	booking on these dates: one night on "First night", else the season's
	advance % or the property's deposit %."""
	from kamra.pricing import advance_percent, stay_season_rules
	if frappe.get_cached_value("Property", property,
	                           "booking_payment_mode") == "First night":
		return True
	rules = stay_season_rules(property, check_in_date, check_out_date,
	                          room_type, rate_plan)
	return advance_percent(property, rules)[0] > 0


def _settle_desk_hold(doc) -> None:
	"""A held desk booking whose payment terms ask for nothing now (_deposit_terms
	on its saved total) never needed to wait: it is Confirmed straight away, as
	public_api.book promotes a pay-at-hotel one."""
	expected = _deposit_terms(doc, float(doc.amount_after_tax or 0))[1]
	if expected > 0:
		return
	frappe.db.set_value("Reservation", doc.name,
	                    {"status": "Confirmed", "hold_expires_on": None})
	doc.reload()
	# the confirmation a Confirmed insert sends (Reservation.after_insert)
	doc._notify_confirmed()


@frappe.whitelist()
@require_perm("Reservation", "handle_stays")
@retry_lost_race(refusal=NOTHING_BOOKED, turn=asked_property)
def create_booking(property: str, room_type: str, check_in_date: str,
                   check_out_date: str, guest_name: str,
                   phone: str | None = None, adults: int = 2,
                   children: int = 0, meal_plan: str | None = None,
                   rate_plan: str | None = None,
                   voucher_code: str | None = None,
                   booking_type: str = "Individual",
                   company: str | None = None,
                   group_booking: str | None = None,
                   source: str = "Manual", assign_room: int = 1,
                   travel_agent: str | None = None,
                   booked_by_name: str | None = None,
                   booked_by_phone: str | None = None,
                   booker_relation: str | None = None,
                   contact_preference: str | None = None,
                   guest: str | None = None,
                   waitlist: int = 0,
                   addons=None,
                   guest_category: str | None = None,
                   stay_details=None,
                   instructions=None,
                   room: str | None = None,
                   status: str | None = None,
                   idempotency_key: str | None = None,
                   hold_expires_on: str | None = None,
                   over_capacity_reason: str | None = None,
                   over_capacity_guests: int = 0,
                   over_capacity_charge: float = 0,
                   check_in_time: str | None = None,
                   check_out_time: str | None = None,
                   blacklist_override_reason: str | None = None,
                   pets: int = 0,
                   levy_exempt: int = 0,
                   credit_override_reason: str | None = None,
                   booked_via: str | None = None,
                   ota_ref: str | None = None,
                   ota_total: float = 0,
                   ota_commission_pct: float | None = None,
                   marketing_consent: int = 0,
                   market_segment: str | None = None,
                   night_prices=None, tax_resident=None,
                   email: str | None = None, voucher_share: float = 0,
                   short_stay: int = 0, expected_total: float | None = None):
	"""One-call booking: attach to an existing guest profile when given,
	else reuse a profile whose phone and full name both match (a
	blacklisted phone always resolves to its profile) / create one.
	Optional auto room assignment,
	voucher applied, price computed by the engine.

	waitlist=1 parks the stay with no room and status Waitlist - for dates
	that are sold out or restricted; promote it later when a room frees.

	status / idempotency_key / hold_expires_on support Instant public booking
	(ADR-006 / ADR-007). Desk callers leave them unset → Confirmed, or
	Pending Payment with the hold window on a property that holds unpaid
	desk bookings (_desk_booking_waits_for_payment).

	Day use: check_out_date == check_in_date books a same-day stay, priced
	by the quote engine (one billable date). check_in_time / check_out_time
	(HH:MM) are its slot - they place it on the hourly tape and tell
	housekeeping when the room turns; on an overnight stay they are the
	ETA / ETD.

	A stay billed to a company on credit runs the property's credit control
	(kamra.credit) for its amount: a warning comes back as `credit_warning`;
	a block refuses (CREDIT_BLOCKED) unless Finance or a Hotel Admin passes
	`credit_override_reason`, which is logged. Agents can't override.

	night_prices ([{date, price}]) books those nights at the figure the desk
	agreed (tax included when the property's rates include tax) and the rest
	at the rate card; the booking is then priced by hand (auto_price off),
	each typed night is locked in night_rates and logged. The front desk, a
	Revenue Manager or a Hotel Admin may; a voucher, rate plan, company plan, OTA
	total or group block rate with typed nights is refused.

	voucher_share: with a voucher of a fixed amount, the part of it this room
	takes off (pricing.quote voucher_amount), when the web booking of several
	rooms uses it once (public_api.book_rooms). Never more than its value.

	tax_resident ("1" / "0"): where the guest lives, asked on the phone
	where the country taxes by it; the booking is priced with it
	(kamra.localization.residence_on_new_booking).

	short_stay=1: the desk books fewer nights than the minimum (D-HR-202): no
	minimum of nights refuses the booking, today nor when it is changed later
	(Reservation.short_stay). Not for an agent: its booking keeps the minimum.

	email: the guest's, kept on their profile before the stay is saved (a
	confirmation goes out with it). One the desk typed replaces the profile's;
	an agent's only fills an empty one; blank changes nothing.

	expected_total: the amount_after_tax the desk was shown (get_quote). A booking
	that comes out at another one - a room sold, freed or cleaned meanwhile - is
	refused and nothing of it is kept. Left out, it is saved at whatever it
	costs. A booking already made with the same idempotency_key is given back
	whatever this says."""
	from kamra.crs import assert_property_access
	from kamra.kamra.doctype.reservation.reservation import lock_property_for_inventory
	from kamra.reservation_state import find_by_idempotency, lock_sius_for_booking
	assert_property_access(property)
	email = _typed_email(email)
	# Before the free-room read and the stay insert, so a second booking
	# waits and then sees this one.
	lock_property_for_inventory(property)
	assert_stay_length(check_in_date, check_out_date)
	check_in_time, check_out_time = _stay_slot(
		check_in_date, check_out_date, check_in_time, check_out_time)

	# names ("Deluxe", "Breakfast") or codes resolve to this property's IDs;
	# unknown / ambiguous values are refused with the valid options
	from kamra.booking_refs import (resolve_meal_plan, resolve_rate_plan,
	                                resolve_room_type)
	room_type = resolve_room_type(property, room_type)
	meal_plan = resolve_meal_plan(property, meal_plan)
	rate_plan = resolve_rate_plan(property, rate_plan)
	# refused here, before the guest or any inventory is touched
	typed = _check_night_prices(
		property, room_type, check_in_date, check_out_date, night_prices,
		voucher_code=voucher_code, rate_plan=rate_plan, company=company,
		ota_total=ota_total if booked_via else 0, group_booking=group_booking)

	# "MCP" / "Chat" while an agent tool call runs; its bookings are AI Agent
	# bookings whichever agent surface made them
	channel = agent_channel()
	if channel and source == "Manual":
		source = "AI Agent"
	by_agent = bool(channel) or source == "AI Agent"

	# Booked via an OTA and keyed in from its email: tag the site and its
	# reference, and keep the price the OTA charged (as a channel manager
	# booking does). One reference books once. The OTA's commission is its
	# default % (its Travel Agent record of type OTA) unless the desk says.
	from kamra.channel_manager import (canonical_channel,
	                                   channel_commission_pcts,
	                                   lock_channel_rates, set_ota_commission)
	via = canonical_channel(booked_via)
	ota_ref = (ota_ref or "").strip() or None
	if via:
		source = "OTA"
		if ota_commission_pct in (None, ""):
			ota_commission_pct = channel_commission_pcts().get(via)
	_refuse_taken_ota_ref(property, ota_ref, group_booking)

	key = (idempotency_key or "").strip() or None
	if key:
		existing = find_by_idempotency(property, key)
		if existing:
			_assert_key_matches(existing, key, room_type, check_in_date,
			                    check_out_date, guest=guest,
			                    guest_name=guest_name, phone=phone)
			return _booking_replay(existing)

	# An agent that retries a tool call (timeout, lost response, a model
	# that repeats itself) must not book the guest twice. Without a key,
	# an identical agent booking made moments ago is returned instead of a
	# second one. Desk bookings (several identical rooms for one party) are
	# never subject to this guard, nor are group pickups: several identical
	# rooms for one party is what a block is, and the block bounds it.
	if not key and not group_booking and (channel or source == "AI Agent"):
		recent = _recent_agent_duplicate(
			property, room_type, check_in_date, check_out_date,
			guest=guest, guest_name=guest_name, phone=phone,
			meal_plan=meal_plan, rate_plan=rate_plan,
			adults=int(adults or 0), children=int(children or 0),
			waitlist=int(waitlist or 0))
		if recent:
			from kamra.savings import log_action
			log_action(
				"agent_duplicate_booking_blocked", "Reservation", recent,
				property,
				rationale=(f"Identical booking for {guest_name} ({room_type} "
				           f"{check_in_date}→{check_out_date}) was already made "
				           f"in the last {AGENT_DUPLICATE_WINDOW_MINUTES} minutes; "
				           f"returned {recent} instead of booking again"),
				channel=channel or "API")
			out = _booking_replay(recent)
			out["duplicate_of_recent"] = 1
			out["note"] = (
				f"An identical booking ({recent}) was made in the last "
				f"{AGENT_DUPLICATE_WINDOW_MINUTES} minutes, so no new "
				"reservation was created. To book another identical room on "
				"purpose, call again with a new idempotency_key.")
			return out

	if guest:
		if not frappe.db.exists("Guest", guest):
			frappe.throw(_("Guest profile {0} not found.").format(guest))
	else:
		# a phone already on another profile never replaces the typed name,
		# but a blacklisted profile's number still meets its blacklist
		guest = _guest_for_booking(guest_name, phone, property, blacklist_override_reason, email)
	_blacklist_gate(guest, property, blacklist_override_reason)
	_keep_guest_email(guest, email, only_if_empty=by_agent)
	if guest_category:
		frappe.db.set_value("Guest", guest, "guest_category", guest_category)
		if guest_category == "VIP":
			frappe.db.set_value("Guest", guest, "vip", 1)

	voucher = None
	if voucher_code:
		from frappe.utils import date_diff

		from kamra.pricing import validate_voucher
		voucher = validate_voucher(
			property, voucher_code,
			date_diff(check_out_date, check_in_date),
		).name

	# a property can turn room assignment at booking off (Settings > Front Desk);
	# a room the caller named (a walk-in) is still honoured
	from kamra.settings import get_setting
	if not get_setting(property, "assign_room_on_booking"):
		assign_room = 0
	if check_in_date == check_out_date and not get_setting(property, "offer_day_use"):
		frappe.throw(_("This hotel does not sell day-use stays. Book at least one night."))

	if not room and int(assign_room) and not int(waitlist or 0):
		# Serialize hybrid / SIU capacity before reading free rooms (ADR-007).
		lock_sius_for_booking(property, room_type)
		# a group pickup books against its own block, not general inventory
		free = free_rooms(property, room_type, check_in_date,
		                       check_out_date, group_booking=group_booking)
		if free and getdate(check_in_date) <= getdate(nowdate()):
			# arriving today: hand out a room nobody is still checked in to
			# before one whose guest departs today but has not left yet. A
			# guest still in past their departure date is not leaving today:
			# their room is not handed out, as checking in would refuse it
			overdue = overdue_rooms(property)
			free = [r for r in free if r["name"] not in overdue]
			occupied = in_house_rooms(property)
			free = sorted(free, key=lambda r: r["name"] in occupied)
		# SIU path returns plain dicts; legacy SQL returns frappe._dict.
		room = free[0]["name"] if free else None
	elif not int(waitlist or 0):
		lock_sius_for_booking(property, room_type)

	# A desk booking nobody has paid for yet waits like an online one, on a
	# property that asks for it (setting hold_unpaid_desk_bookings)
	desk_hold = _desk_booking_waits_for_payment(
		property, status=status, waitlist=waitlist, source=source, via=via,
		company=company, group_booking=group_booking) and \
		_desk_terms_ask_now(property, room_type, check_in_date, check_out_date,
		                    rate_plan)
	from kamra.link_watch import first_reminder

	doc = frappe.get_doc({
		"doctype": "Reservation",
		"property": property,
		"guest": guest,
		"room_type": room_type,
		"room": room,
		"check_in_date": check_in_date,
		"check_out_date": check_out_date,
		"adults": int(adults),
		"children": int(children),
		"pets": max(0, int(pets or 0)),
		"levy_exempt": 1 if int(levy_exempt or 0) else 0,
		"short_stay": 1 if cint(short_stay) and not by_agent else 0,
		"meal_plan": meal_plan or None,
		"rate_plan": rate_plan or None,
		"voucher": voucher,
		"voucher_share": max(0.0, float(voucher_share or 0)) if voucher else 0,
		"booking_type": booking_type,
		# corporate business defaults to the Corporate segment
		"market_segment": market_segment or ("Corporate" if company else None),
		"company": company or None,
		"group_booking": group_booking or None,
		"source": source,
		"is_day_use": 1 if check_in_date == check_out_date else 0,
		"planned_check_in_time": check_in_time,
		"planned_check_out_time": check_out_time,
		"travel_agent": travel_agent or None,
		"booked_by_name": booked_by_name or None,
		# read with the property's country, like the guest's (#468); a CRS
		# leg copying an older itinerary's booker phone is read here too
		"booked_by_phone": _phone_for(booked_by_phone, property) or None,
		"booker_relation": booker_relation or None,
		"contact_preference": contact_preference
			or ("Booker" if booked_by_name else "Guest"),
		"auto_price": 1,
		"idempotency_key": key,
		"hold_expires_on": hold_expires_on or None,
		"link_reminder_on": first_reminder() if desk_hold else None,
	})
	if int(waitlist or 0):
		doc.status = "Waitlist"
	elif status:
		doc.status = status
	elif desk_hold:
		doc.status = "Pending Payment"
	if via:
		doc.channel, doc.ota_ref = via, ota_ref
		# who collects it, as far as the site alone says; its sale completes it
		# when it comes in through the channel manager
		from kamra.channel_payments import apply_to as apply_collection
		apply_collection(doc, {"channel": via})
		if float(ota_total or 0) > 0:
			doc.auto_price = 0
			doc.amount_after_tax = float(ota_total)
			lock_channel_rates(doc, float(ota_total))
	elif doc.get("group_booking"):
		# a room picked up from a block bills the group's negotiated rate,
		# priced by the engine like any agreed rate
		from kamra.group_blocks import group_rate
		doc.agreed_rate = group_rate(doc.group_booking, doc.room_type)

	# Booking a party above the room's capacity is a decision someone makes
	# by arrangement; the reason is what records who agreed it, and the
	# reservation refuses without one.
	if (over_capacity_reason or "").strip():
		doc.over_capacity_reason = over_capacity_reason.strip()
	if over_capacity_guests:
		doc.over_capacity_guests = int(over_capacity_guests)
	if over_capacity_charge:
		doc.over_capacity_charge = float(over_capacity_charge)

	# The desk's nightly prices: Reservation.keep_hand_set_nights prices the
	# booking with them in this first save (typed nights at the typed price,
	# the rest at the rate card) and locks the nights.
	if typed:
		doc.auto_price = 0
		doc.set("night_rates", [{"stay_date": d, "hand_price": float(p)}
		                        for d, p in sorted(typed.items())])

	# extras chosen at booking - priced from the Experience, posted to the
	# folio the moment it opens
	if isinstance(addons, str):
		addons = frappe.parse_json(addons)
	for a in addons or []:
		exp = frappe.db.get_value(
			"Experience", a.get("experience"),
			["experience_name", "price", "gst_rate"], as_dict=True)
		if not exp:
			continue
		qty = float(a.get("qty") or 1)
		doc.append("addons", {
			"experience": a["experience"],
			"description": exp.experience_name,
			"qty": qty,
			"rate": float(exp.price or 0),
			"amount": qty * float(exp.price or 0),
			"gst_rate": float(exp.gst_rate or 0),
		})

	# Arrival, transport, purpose and service flags - the details a real
	# front desk collects. Whitelisted so a caller can't set arbitrary fields.
	_STAY_KEYS = {
		"arrival_mode", "arrival_ref", "arrival_datetime", "pickup_required",
		"pickup_note", "departure_mode", "departure_ref", "departure_datetime",
		"drop_required", "drop_note", "purpose", "extra_beds", "infants",
		"valet_parking", "early_checkin", "late_checkout",
		"needs_accessible", "needs_connecting",
	}
	if isinstance(stay_details, str):
		stay_details = frappe.parse_json(stay_details)
	for k, v in (stay_details or {}).items():
		if k in _STAY_KEYS and v not in (None, ""):
			doc.set(k, v)

	# Special instructions, each routed to the team that acts on it.
	if isinstance(instructions, str):
		instructions = frappe.parse_json(instructions)
	for ins in instructions or []:
		if ins.get("instruction"):
			doc.append("instructions", {
				"department": ins.get("department") or "Front Desk",
				"instruction": ins["instruction"],
			})
	# One-tap service flags become instructions for the right department, so
	# a pickup or a valet request reaches the people who fulfil it.
	for flag, dept, text in (
		("pickup_required", "Transport", "Airport / station pickup"),
		("drop_required", "Transport", "Airport / station drop"),
		("valet_parking", "Concierge", "Valet parking"),
		("early_checkin", "Front Desk", "Early check-in requested"),
		("late_checkout", "Front Desk", "Late check-out requested"),
	):
		if doc.get(flag):
			note = text
			if flag == "pickup_required" and doc.get("arrival_ref"):
				note = f"{text} · {doc.arrival_ref}"
			doc.append("instructions", {
				"department": dept, "instruction": note, "status": "Open",
			})

	# A company on credit: check its credit for this stay. The booking is
	# priced on insert, so it is checked straight after, inside a savepoint
	# that a refusal rolls back (a group loop that catches the error must
	# not keep the room).
	from kamra.credit import credit_applies, credit_policy
	gate_credit = (credit_applies(company) and doc.status != "Waitlist"
	               and credit_policy(property) != "off")
	# Concurrent bookings race on tabSeries (RES-YYYY-#####); retry instead
	# of returning HTTP 500 QueryDeadlockError (#344).
	from kamra import localization as loc
	loc.residence_on_new_booking(loc.pack_for(property), doc, tax_resident)
	credit = None
	for attempt in (1, 2, 3):
		try:
			if gate_credit:
				frappe.db.savepoint("kamra_credit_gate")
			doc.insert(ignore_permissions=True)
			if gate_credit:
				from kamra.credit import enforce_company_credit
				try:
					credit = enforce_company_credit(
						company, property, float(doc.amount_after_tax or 0),
						override_reason=credit_override_reason,
						context="booking", reference_doctype="Reservation",
						reference_name=doc.name)
				except frappe.QueryDeadlockError:
					raise  # the whole transaction is gone, this booking included
				except Exception:
					frappe.db.rollback(save_point="kamra_credit_gate")
					raise
			break
		except frappe.DuplicateEntryError:
			existing = None
			if getattr(doc, "ota_live_key", None):
				existing = frappe.db.get_value(
					"Reservation", {"ota_live_key": doc.ota_live_key}, "name")
			if existing:
				frappe.throw(_("OTA booking {0} is already reservation {1}.").format(
					ota_ref or doc.ota_ref, existing))
			raise
		except frappe.QueryDeadlockError:
			frappe.db.rollback()
			# the request starts over, and picks the room again (kamra.lost_race)
			if attempt == 3 or frappe.flags.kamra_retrying:
				raise
			# Guest may have been created in the rolled-back transaction
			if not frappe.db.exists("Guest", guest):
				guest = _guest_for_row(guest_name, phone, property, email)
			_keep_guest_email(guest, email, only_if_empty=by_agent)  # rolled back too
			payload = doc.as_dict()
			payload.pop("name", None)
			payload["guest"] = guest
			doc = frappe.get_doc(payload)
	if via:
		set_ota_commission(doc, ota_commission_pct)
	if typed:
		_record_night_prices(doc, typed)
	if desk_hold:
		_settle_desk_hold(doc)
	_require_quoted_total(doc, expected_total)

	from kamra.savings import log_action
	log_action(
		action_type="create_reservation",
		reference_doctype="Reservation",
		reference_name=doc.name,
		property=property,
		minutes_saved=8 if source == "AI Agent" else 0,
		rationale=f"Booked {room_type} {check_in_date}→{check_out_date} for {guest_name}",
		channel=channel or ("API" if source == "AI Agent" else "Desk"),
	)
	if cint(marketing_consent):
		from kamra.privacy import set_marketing_consent
		set_marketing_consent(doc.guest, 1, "Desk", property)
	out = _booking_result(doc)
	if credit and not credit["ok"]:
		out["credit_warning"] = {
			"company": company, "reasons": credit["reasons"],
			"overridden": bool(credit.get("overridden"))}
	return out


@frappe.whitelist()
@require_perm("Reservation", "plan_stays")
def waitlist(property: str):
	"""All waitlisted stays for the property, by arrival date."""
	return frappe.get_all(
		"Reservation",
		filters={"property": property, "status": "Waitlist"},
		fields=["name", "guest_name", "room_type", "check_in_date",
		        "check_out_date", "nights", "adults", "children",
		        "amount_after_tax"],
		order_by="check_in_date asc")


@frappe.whitelist()
@require_perm("Reservation", "handle_stays")
@retry_lost_race(turn=stay_property)
def promote_waitlist(reservation: str):
	"""Promote a waitlisted stay to Confirmed when a room is free for its
	dates. Assigns the first free room; the overlap guard validates it."""
	doc = frappe.get_doc("Reservation", reservation)
	if doc.status != "Waitlist":
		frappe.throw(_("Only waitlisted reservations can be promoted."))
	from kamra.kamra.doctype.reservation.reservation import uses_member_rooms
	# a whole villa with no rooms of its own is confirmed without one: saving
	# runs the same capacity and villa lockout checks as any booking
	if not uses_member_rooms(doc.property, doc.room_type):
		free = free_rooms(doc.property, doc.room_type,
		                       doc.check_in_date, doc.check_out_date)
		if not free:
			frappe.throw(_("Still no room free for those dates."))
		doc.room = free[0]["name"]
	doc.status = "Confirmed"
	doc.save(ignore_permissions=True)
	from kamra.savings import log_action
	log_action("waitlist_promote", "Reservation", doc.name, doc.property,
	           rationale="Promoted from waitlist"
	           + (f" into {doc.room}" if doc.room else ""))
	return {"ok": True, "reservation": doc.name, "room": doc.room}


@frappe.whitelist()
@require_perm("Reservation", "handle_stays")
def waitlist_ready(property: str):
	"""Waitlisted stays that CAN now be accommodated - a room is free for
	their dates. This is the signal the voice/WhatsApp agent watches so it
	can proactively reach the guest the moment a room opens."""
	from kamra.siu.availability import free_to_sell

	ready = []
	for r in frappe.get_all(
			"Reservation",
			filters={"property": property, "status": "Waitlist"},
			fields=["name", "guest", "guest_name", "room_type",
			        "check_in_date", "check_out_date", "nights",
			        "adults", "children", "amount_after_tax"]):
		free = free_to_sell(property, r.room_type,
		                    r.check_in_date, r.check_out_date)
		if free:
			r["rooms_free"] = free
			r["phone"] = frappe.db.get_value(
				"Guest", r.guest, "phone") if r.guest else None
			ready.append(r)
	return ready


def _sleeps_at_most(property: str, room_type: str) -> int:
	"""How many guests a room type sleeps, as pricing.priced_party compares them;
	0 for one that is not there (create_booking says so)."""
	from kamra.booking_refs import resolve_room_type
	from kamra.pricing import full_occupancy
	try:
		return full_occupancy(frappe.get_cached_doc("Room Type", resolve_room_type(property, room_type)))
	except frappe.ValidationError:
		frappe.clear_last_message()
		return 0


def _created_by_row(made: dict) -> None:
	"""`made`: the rooms of a group by their row, in the order they were saved. A
	group with no main room is led by the room created first (folio.open_group_folio):
	the first row."""
	if list(made) == sorted(made):
		return
	names = [made[i] for i in sorted(made)]
	stamps = sorted(frappe.db.get_value("Reservation", name, "creation") for name in names)
	for name, stamp in zip(names, stamps, strict=True):
		frappe.db.set_value("Reservation", name, "creation", stamp, update_modified=False)


@frappe.whitelist()
@require_perm("Group Booking", "book_group")
@retry_lost_race(turn=asked_property, refusal=NOTHING_BOOKED)
def create_group_booking(property: str, group_name: str, check_in_date: str,
                         check_out_date: str, rooms: str | list,
                         guest_name: str, phone: str | None = None,
                         company: str | None = None,
                         meal_plan: str | None = None,
                         rate_plan: str | None = None,
                         booked_via: str | None = None,
                         ota_ref: str | None = None,
                         ota_total: float = 0,
                         ota_commission_pct: float | None = None,
                         group_type: str | None = None,
                         master_index: int | None = None,
                         master_pays: str | None = None,
                         stay_details=None,
                         email: str | None = None,
                         tax_resident=None, short_stay: int = 0):
	"""Create a Group Booking plus one reservation per requested room.
	`stay_details` (as in create_booking, e.g. needs_connecting) goes on
	every room. `email` (as in create_booking) is `guest_name`'s: a room with
	another guest's name does not take it. `tax_resident` (as in
	create_booking) is one answer for every room, and so is `short_stay`.
	`rooms` = [{"room_type": <name>, "count": 2, "room": <optional>,
	"guest_name": <optional>, "night_prices": <optional>}, ...] (JSON string
	ok). A row's `night_prices` ([{date, price}], as in create_booking) price
	that row's rooms night by night; every row keeps its own.

	`master_index` picks the main room (the index of the room as expanded
	by count, default the first): its guest pays what `master_pays` covers
	(a key of folio.COMPANY_BILLING_DEFAULTS, default "Room only") for every
	room on one group bill. If that room could not be booked, the next one
	made is the main room. Pass neither to keep a plain group.

	Booked via an OTA (see create_booking): every room carries the site and
	the one OTA reference, and the sold total (`ota_total`, tax included) is
	split across the rooms in proportion to their rate-card prices, each
	room locked to its share.

	The bigger rooms are saved first, as book_rooms does: each is priced before
	the booking takes a smaller one, as the desk was shown it, whatever the order
	of the rows. `created`, `skipped` and the main room go by the rows, and so
	does which room was created first."""
	from kamra.kamra.doctype.reservation.reservation import lock_property_for_inventory
	lock_property_for_inventory(property)  # first, as every booking does: what it reads next is what the one before left
	assert_stay_length(check_in_date, check_out_date)
	email = _typed_email(email)  # before the group is made
	if isinstance(rooms, str):
		rooms = json.loads(rooms)
	lines = [spec for spec in rooms for _n in range(int(spec.get("count", 1)))]
	from kamra.folio import COMPANY_BILLING_DEFAULTS
	with_master = master_index is not None or bool(master_pays)
	if master_pays and master_pays not in COMPANY_BILLING_DEFAULTS:
		frappe.throw(_("master_pays must be one of: {0}").format(
			", ".join(COMPANY_BILLING_DEFAULTS)))

	ota_ref = (ota_ref or "").strip() or None
	_refuse_taken_ota_ref(property, ota_ref)  # before the group is made
	shares = [0.0] * len(lines)
	total = float(ota_total or 0) if booked_via else 0
	if total > 0 and lines:
		weights = [float(get_quote(
			property, spec["room_type"], check_in_date, check_out_date,
			adults=int(spec.get("adults", 2)),
			children=int(spec.get("children", 0)),
			meal_plan=spec.get("meal_plan") or meal_plan, rate_plan=rate_plan,
			company=company, short_stay=short_stay, booked_via=booked_via).get("amount_after_tax") or 0) for spec in lines]
		if not sum(weights):
			weights = [1.0] * len(lines)
		for i, w in enumerate(weights):
			shares[i] = round(total * w / sum(weights), 2)
		shares[-1] = round(total - sum(shares[:-1]), 2)  # rounding

	# Nights a room was priced by hand are checked for every room before the
	# group is made: a refusal must stop the booking, not show up later as a
	# room skipped from the group.
	for spec in lines:
		if spec.get("night_prices"):
			from kamra.booking_refs import resolve_room_type
			from kamra.pricing import quote as price_quote
			rt = resolve_room_type(property, spec["room_type"])
			typed = _check_night_prices(
				property, rt, check_in_date, check_out_date,
				spec["night_prices"], rate_plan=rate_plan, company=company,
				ota_total=total)
			price_quote(property, rt, check_in_date, check_out_date,
			            int(spec.get("adults", 2)), int(spec.get("children", 0)),
			            company=company or None, short_stay=bool(cint(short_stay)), night_prices=[
			                {"date": d, "price": str(p)} for d, p in typed.items()])

	group = frappe.get_doc({
		"doctype": "Group Booking",
		"property": property,
		"group_name": group_name,
		"company": company or None,
		"group_type": group_type or None,
		"check_in_date": check_in_date,
		"check_out_date": check_out_date,
		"status": "Confirmed",
	}).insert(ignore_permissions=True)

	made, refused = {}, {}  # by row
	for i in sorted(range(len(lines)), key=lambda n: -_sleeps_at_most(property, lines[n]["room_type"])):
		spec, share = lines[i], shares[i]
		try:
			res = create_booking(
				property=property,
				room_type=spec["room_type"],
				room=spec.get("room"),
				check_in_date=check_in_date,
				check_out_date=check_out_date,
				guest_name=spec.get("guest_name") or guest_name,
				phone=spec.get("phone") or phone,
				email=email if _collapse(spec.get("guest_name") or guest_name).casefold()
				== _collapse(guest_name).casefold() else None,
				adults=int(spec.get("adults", 2)),
				children=int(spec.get("children", 0)),
				meal_plan=spec.get("meal_plan") or meal_plan,
				rate_plan=rate_plan,
				booking_type="Corporate" if company else "Group",
				company=company,
				group_booking=group.name,
				booked_via=booked_via,
				ota_ref=ota_ref,
				ota_total=share,
				ota_commission_pct=ota_commission_pct,
				night_prices=spec.get("night_prices"),
				stay_details=stay_details,
				tax_resident=tax_resident,
				short_stay=short_stay,
			)
			made[i] = res["reservation"]
		except LOST:
			raise  # the group and the rooms before this one go with it
		except Exception as e:
			refused[i] = {"room_type": spec["room_type"], "reason": str(e)}

	created, skipped = ([by_row[i] for i in sorted(by_row)] for by_row in (made, refused))
	main = next((made[i] for i in sorted(made) if i >= int(master_index or 0)), None)
	_created_by_row(made)
	if not created:
		# no room could be booked: leave no empty group behind
		frappe.delete_doc("Group Booking", group.name, ignore_permissions=True, force=True)
		frappe.clear_messages()
		frappe.throw(_("No room could be booked, so the group was not created. {0}").format(
			"; ".join(dict.fromkeys(s["reason"] for s in skipped))))
	if with_master and created:
		group.db_set({"master_reservation": main or created[0],
		              "master_pays": master_pays or "Room only"})
	return {"group_booking": group.name, "created": created, "skipped": skipped,
	        "master_reservation": group.get("master_reservation")}


@frappe.whitelist(methods=["GET"])
@require_perm("Group Booking", "rooming_template")
def rooming_list_template(property: str):
	"""An Excel rooming list for the group booking screen to paste or
	upload: Name, Phone, Room type (a dropdown of this property's room
	types) and Other guests, with a sheet explaining how to fill it."""
	from io import BytesIO

	from openpyxl import Workbook
	from openpyxl.styles import Font, PatternFill
	from openpyxl.worksheet.datavalidation import DataValidation

	from kamra.crs import assert_property_access
	assert_property_access(property)
	types = frappe.get_all("Room Type", filters={"property": property},
	                       pluck="room_type_name", order_by="room_type_name asc")
	wb = Workbook()
	ws = wb.active
	ws.title = "Rooming List"
	headers = ["Name", "Phone", "Room type", "Other guests"]
	for c, h in enumerate(headers, 1):
		cell = ws.cell(row=1, column=c, value=h)
		cell.font = Font(name="Arial", bold=True, color="FFFFFF")
		cell.fill = PatternFill("solid", fgColor="0F766E")
	for r in range(2, 202):
		ws.cell(row=r, column=2).number_format = "@"  # keep +91... as typed
	for col, width in zip("ABCD", (30, 18, 18, 40), strict=True):
		ws.column_dimensions[col].width = width
	ws.freeze_panes = "A2"
	if types:
		# a range, not an inline list: no length limit, and commas are safe
		lists = wb.create_sheet("Lists")
		for i, room_type in enumerate(types, 1):
			lists.cell(row=i, column=1, value=room_type)
		lists.sheet_state = "hidden"
		dv = DataValidation(type="list", formula1=f"Lists!$A$1:$A${len(types)}",
		                    allow_blank=True)
		dv.add("C2:C201")
		ws.add_data_validation(dv)
	help_ws = wb.create_sheet("How to use")
	for i, line in enumerate([
		"One guest per row: the guest the room is booked for.",
		"Name is required. Phone, Room type and Other guests are optional.",
		"Room type: pick from the list. Empty = any room of the group.",
		"Other guests: everyone else staying in that room, separated by ; (e.g. Ravi Rao; Meera Rao).",
		"Do not add the main guest - they are already room 1.",
		"In Kamra: copy the rows (with the header) and use Paste from Excel,",
		"or File > Save As > CSV and use Upload CSV.",
	], 1):
		help_ws.cell(row=i, column=1, value=line).font = Font(name="Arial")
	help_ws.column_dimensions["A"].width = 95
	buf = BytesIO()
	wb.save(buf)
	frappe.response["filename"] = "rooming-list-template.xlsx"
	frappe.response["filecontent"] = buf.getvalue()
	frappe.response["type"] = "binary"


@frappe.whitelist(methods=["POST"])
@require_perm("Group Booking", "book_group")
@retry_lost_race(turn=asked_property, refusal=NOTHING_BOOKED)
def create_group_with_rooming_list(property: str, group_name: str,
                                   check_in_date: str, check_out_date: str,
                                   blocks, guests=None,
                                   phone: str | None = None,
                                   company: str | None = None,
                                   group_type: str | None = None,
                                   cutoff_date: str | None = None,
                                   master_index: int | None = None,
                                   master_pays: str | None = None,
                                   attrition_pct: float = 0,
                                   deposit_due: float = 0,
                                   quotation_only: int = 0):
	"""The desk's group flow: group -> room blocks -> rooming list ->
	reservations. A Confirmed group holds `blocks` ([{room_type,
	rooms_blocked, block_rate, nightly_counts}]) off sale - nightly_counts
	({"YYYY-MM-DD": rooms}) when the number differs night to night, and
	block_rate the negotiated rate its rooms are billed. Each `guests` row
	({room_type, guest_name, phone, others, check_in_date, check_out_date})
	is booked now against that hold, on the group's dates or its own nights
	inside them. Blocked rooms with no guest stay held until the cutoff.

	`master_index` is the guests row whose room pays `master_pays` for the
	group (omit both, or pass `company`, for a company-paid group).
	`quotation_only` saves an Open group (a proposal): nothing is held or
	booked until the block is confirmed. Everything is checked before the
	group is made, so a refusal leaves nothing behind."""
	import json as _json

	from kamra.booking_refs import resolve_room_type
	from kamra.folio import COMPANY_BILLING_DEFAULTS
	from kamra.group_blocks import group_nights, parse_nightly
	from kamra.siu.availability import free_to_sell

	blocks = frappe.parse_json(blocks) if isinstance(blocks, str) else (blocks or [])
	guests = frappe.parse_json(guests) if isinstance(guests, str) else (guests or [])
	quote_only = bool(cint(quotation_only))
	if quote_only:
		guests = []
	from kamra.kamra.doctype.reservation.reservation import lock_property_for_inventory
	lock_property_for_inventory(property)  # first, as every booking does
	assert_stay_length(check_in_date, check_out_date)
	from kamra.business_date import hotel_today
	if getdate(check_in_date) < getdate(hotel_today(property, nowdate())):
		frappe.throw(_("Check-in {0} has already passed. Pick today or a later date.")
		             .format(formatdate(check_in_date, "dd/MM/yyyy")))
	if getdate(check_out_date) <= getdate(check_in_date):
		frappe.throw(_("Departure must be after arrival."))
	if master_pays and master_pays not in COMPANY_BILLING_DEFAULTS:
		frappe.throw(_("master_pays must be one of: {0}").format(
			", ".join(COMPANY_BILLING_DEFAULTS)))
	if not 0 <= flt(attrition_pct) <= 100:
		frappe.throw(_("Allowed shortfall must be between 0 and 100%."))

	nights = group_nights(check_in_date, check_out_date)
	counts: dict[str, dict[str, int]] = {}  # room type -> night -> rooms
	rates: dict[str, float] = {}
	for b in blocks:
		rt = resolve_room_type(property, b.get("room_type"))
		flat = cint(b.get("rooms_blocked"))
		nightly = parse_nightly(b.get("nightly_counts") or b.get("nightly"))
		row = counts.setdefault(rt, {d: 0 for d in nights})
		for d in nights:
			row[d] += nightly.get(d, flat) if nightly else flat
		if flt(b.get("block_rate")) > 0:
			rates[rt] = flt(b.get("block_rate"))
	counts = {rt: c for rt, c in counts.items() if any(c.values())}
	if not counts:
		frappe.throw(_("Block at least one room."))
	if rates and not _can_set_rate():
		frappe.throw(_("Only a Revenue Manager or Hotel Admin can set a group rate."),
		             frappe.PermissionError)

	short = []
	for rt, by_night in (counts.items() if not quote_only else []):
		if len(set(by_night.values())) == 1:
			n = by_night[nights[0]]
			free = free_to_sell(property, rt, check_in_date, check_out_date)
			if free < n:
				short.append(_("{0}: {1} blocked, {2} free").format(rt, n, free))
			continue
		for d, n in by_night.items():
			night_end = str(add_days(d, 1))
			free = free_to_sell(property, rt, d, night_end) if n else 0
			if free < n:
				short.append(_("{0} on {1}: {2} blocked, {3} free").format(rt, d, n, free))
	if short:
		frappe.throw(_("Not enough rooms for these dates. {0}").format("; ".join(short)))

	used: dict[str, dict[str, int]] = {rt: {d: 0 for d in nights} for rt in counts}
	for gst in guests:
		gst["room_type"] = resolve_room_type(property, gst.get("room_type"))
		if not (gst.get("guest_name") or "").strip():
			frappe.throw(_("Every rooming list row needs a guest name."))
		gci = str(getdate(gst.get("check_in_date") or check_in_date))
		gco = str(getdate(gst.get("check_out_date") or check_out_date))
		if not (getdate(check_in_date) <= getdate(gci) < getdate(gco) <= getdate(check_out_date)):
			frappe.throw(_("{0}: the stay must be inside the group's dates.").format(gst["guest_name"]))
		gst["check_in_date"], gst["check_out_date"] = gci, gco
		if gst["room_type"] not in counts:
			frappe.throw(_("No rooms blocked for {0}.").format(gst["room_type"]))
		for d in group_nights(gci, gco):
			used[gst["room_type"]][d] += 1
			if used[gst["room_type"]][d] > counts[gst["room_type"]][d]:
				frappe.throw(_("More guests than blocked rooms for {0} on {1}.")
				             .format(gst["room_type"], d))
	with_master = not company and (master_index is not None or bool(master_pays))
	if with_master and not guests and not quote_only:
		frappe.throw(_("Name the main room's guest in the rooming list."))

	blocked = {rt: max(c.values()) for rt, c in counts.items()}
	group = frappe.get_doc({
		"doctype": "Group Booking",
		"property": property,
		"group_name": group_name,
		"company": company or None,
		"group_type": group_type or None,
		"check_in_date": check_in_date,
		"check_out_date": check_out_date,
		"cutoff_date": cutoff_date or None,
		"attrition_pct": flt(attrition_pct),
		"deposit_due": flt(deposit_due),
		"status": "Open" if quote_only else "Confirmed",
		"blocks": [{
			"room_type": rt, "rooms_blocked": blocked[rt],
			"block_rate": rates.get(rt, 0),
			"nightly_counts": _json.dumps(c) if len(set(c.values())) > 1 else None,
		} for rt, c in counts.items()],
	}).insert(ignore_permissions=True)

	warnings = []
	made, refused = {}, {}  # by row
	# the bigger rooms first and with this block's own rooms still free, as
	# create_group_booking: each is saved at the price the block was shown
	for i in sorted(range(len(guests)), key=lambda n: -_sleeps_at_most(property, guests[n]["room_type"])):
		gst = guests[i]
		others = split_names(gst.get("others"))
		capacity = cint(frappe.get_cached_value("Room Type", gst["room_type"], "adults_capacity")) or 2
		name = gst["guest_name"].strip()
		row_phone = gst.get("phone") or (phone if i == cint(master_index) else None)
		sp = f"kamra_group_guest_{i}"
		frappe.db.savepoint(sp)
		frappe.flags.kamra_group_being_booked = group.name
		try:
			res = create_booking(
				property=property, room_type=gst["room_type"],
				check_in_date=gst["check_in_date"], check_out_date=gst["check_out_date"],
				guest_name=name, phone=row_phone,
				guest=_guest_for_row(name, row_phone, property),
				# the guest and the others named with them, as far as the room sleeps
				adults=cint(gst.get("adults")) or min(1 + len(others), capacity),
				children=cint(gst.get("children")),
				booking_type="Corporate" if company else "Group",
				company=company, group_booking=group.name, source="Manual")
		except LOST:
			raise  # the group and the rooms before this one go with it
		except Exception as e:
			frappe.db.rollback(save_point=sp)
			frappe.clear_messages()
			refused[i] = {"room_type": gst["room_type"], "guest_name": name, "reason": str(e)}
			continue
		finally:
			frappe.flags.kamra_group_being_booked = None
		made[i] = res["reservation"]
		if others:
			# the room is booked: a failure here is a note, not a skipped room
			sp_names = f"kamra_group_names_{i}"
			frappe.db.savepoint(sp_names)
			try:
				add_occupant_names(res["reservation"], others)
			except frappe.QueryDeadlockError:
				raise  # the whole transaction is gone, the group and the rooms before this one included
			except Exception as e:
				frappe.db.rollback(save_point=sp_names)
				frappe.clear_messages()
				warnings.append({"reservation": res["reservation"], "guest_name": name,
				                 "reason": str(e)})

	created, skipped = ([by_row[i] for i in sorted(by_row)] for by_row in (made, refused))
	main = next((made[i] for i in sorted(made) if i >= cint(master_index)), None)
	_created_by_row(made)
	if with_master and created:
		group.db_set({"master_reservation": main or created[0],
		              "master_pays": master_pays or "Room only"})
	elif with_master and quote_only:
		group.db_set("master_pays", master_pays or "Room only")
	from kamra.savings import log_action
	log_action("group_created", "Group Booking", group.name, property,
	           rationale=(f"{group_name}: quotation for {sum(blocked.values())} rooms"
	                      if quote_only else
	                      f"{group_name}: {sum(blocked.values())} rooms blocked, "
	                      f"{len(created)} named on the rooming list"),
	           channel=agent_channel() or "Desk")
	return {"group_booking": group.name, "status": group.status,
	        "created": created, "skipped": skipped, "warnings": warnings,
	        "blocked": sum(blocked.values()),
	        "held": 0 if quote_only else max(0, sum(blocked.values()) - len(created)),
	        "cutoff_date": str(group.cutoff_date or ""),
	        "master_reservation": group.get("master_reservation")}


def _block_hold(property: str, room_type: str, check_in_date: str,
                check_out_date: str, for_group: str | None = None) -> int:
	"""Rooms held by confirmed group blocks overlapping the window that
	haven't been picked up yet (kamra.group_blocks). A block stops holding
	once its cutoff passes; the scheduler then writes the release record.
	The group's own pickups see their held rooms, not a shortage."""
	from kamra.group_blocks import block_hold
	return block_hold(property, room_type, check_in_date, check_out_date,
	                  for_group=for_group)


@frappe.whitelist()
@require_perm("Room", "view_availability")
def inventory_availability(property: str, check_in_date: str, check_out_date: str,
                           room_type: str | None = None, siu: str | None = None,
                           include_reasons: int = 0):
	"""Sellable Unit availability (ADR-003). Prefer this over ad-hoc room SQL."""
	assert_stay_length(check_in_date, check_out_date)
	from kamra.siu.availability import availability as avail
	return avail(
		property,
		siu=siu or None,
		room_type=room_type or None,
		check_in_date=check_in_date,
		check_out_date=check_out_date,
		include_reasons=bool(int(include_reasons or 0)),
	)


@frappe.whitelist()
@require_perm("Reservation", "handle_stays")
def available_rooms(property: str, room_type: str, check_in_date: str,
                    check_out_date: str, group_booking: str | None = None,
                    ready_now: int = 0, accessible: int = 0):
	"""Rooms of a type with no overlapping live reservation - the same
	logic the double-booking guard enforces, exposed as a query. Confirmed
	group blocks hold their unsold rooms out of general sale; pass the
	group to book against its own block.

	A stay may start on another's departure date, so a room whose guest
	departs today is "free" for a booking. Pass ready_now=1 when the guest
	is being put in the room now (check-in, walk-in, allocation for today):
	a room whose occupant is still Checked In is then left out until they
	check out - the same rule Reservation.validate_room_vacant enforces.

	accessible=1 keeps only rooms marked Accessible (#536)."""
	assert_stay_length(check_in_date, check_out_date)
	return free_rooms(property, room_type, check_in_date, check_out_date, group_booking,
	                  ready_now, accessible)


@require_perm("Reservation", "handle_stays")
def free_rooms(property: str, room_type: str, check_in_date: str,
               check_out_date: str, group_booking: str | None = None,
               ready_now: int = 0, accessible: int = 0):
	"""available_rooms for the code: a saved stay is served whatever its length."""
	# Prefer Sellable Unit availability when SIUs exist for this type
	# (ADR-003). Fall back to legacy Room SQL during migration.
	rooms = None
	from kamra.siu.availability import has_active_sius
	if has_active_sius(property, room_type):
		from kamra.siu.availability import available_rooms_via_siu
		rooms = available_rooms_via_siu(
			property, room_type, check_in_date, check_out_date
		)
	if rooms is None:
		rooms = _available_rooms_raw(property, room_type, check_in_date,
		                             check_out_date)
	if int(ready_now or 0) and getdate(check_in_date) <= getdate(nowdate()):
		occupied = in_house_rooms(property) | awaited_rooms(property)
		rooms = [r for r in (rooms or []) if r["name"] not in occupied]
	hold = _block_hold(property, room_type, check_in_date, check_out_date,
	                   for_group=group_booking)
	if hold:
		rooms = rooms[:max(0, len(rooms) - hold)]
	if int(accessible or 0):
		ok = set(frappe.get_all("Room", pluck="name",
		                        filters={"property": property, "accessible": 1}))
		rooms = [r for r in rooms or [] if r["name"] in ok]
	# Always frappe._dict so callers can use row["name"] or row.name.
	return [frappe._dict(r) for r in (rooms or [])]


@frappe.whitelist()
@require_perm("Reservation", "handle_stays")
def rooms_to_sell(property: str, check_in_date: str, check_out_date: str,
                  ready_now: int = 0):
	"""For each room type on sale, how many stays can still be sold for these
	dates by the rules saving a booking applies. Stays with no room number
	count, so a figure can be lower than the rooms available_rooms lists.
	`without_room` is true when no room can be given for the whole stay but a
	booking without a room number would still be accepted. `by_moving`: it would,
	and giving other rooms to stays still to arrive leaves one free every night
	(stays_left, the count the price of a bigger room goes by: priced_party).
	Pass ready_now=1 for a guest taking the room now: then never by moving."""
	from kamra.kamra.doctype.reservation.reservation import uses_member_rooms
	from kamra.siu.availability import can_save_without_room, free_to_sell, stays_left

	assert_stay_length(check_in_date, check_out_date)
	if getdate(check_out_date) < getdate(check_in_date):
		frappe.throw(_("Check-out cannot be before check-in."))
	out = {}
	for room_type in frappe.get_all(
			"Room Type", filters={"property": property, "disabled": 0},
			pluck="name"):
		free = free_to_sell(property, room_type, check_in_date, check_out_date,
		                    ready_now=cint(ready_now))
		# a guest taking a room now needs one: a whole villa with no rooms of
		# its own can be booked, but has none to hand over
		if cint(ready_now) and uses_member_rooms(property, room_type):
			free = 0
		without_room = not free and can_save_without_room(
			property, room_type, check_in_date, check_out_date)
		out[room_type] = {
			"free": free,
			"without_room": without_room,
			"by_moving": bool(without_room and not cint(ready_now) and stays_left(
				property, room_type, check_in_date, check_out_date) > 0),
		}
	return out


def in_house_rooms(property: str) -> set[str]:
	"""Rooms a guest is checked in to right now, whatever their departure
	date says - they stay occupied until the guest checks out."""
	return set(frappe.get_all(
		"Reservation",
		filters={"property": property, "status": "Checked In",
		         "room": ("is", "set"),
		         "check_in_date": ("<=", nowdate())},
		pluck="room"))


def awaited_rooms(property: str, exclude: str | list | None = None) -> set[str]:
	"""Rooms of the stays booked on the web past midnight to walk in right then
	(business_date.booked_to_arrive_now) that leave today and are still to come:
	theirs until its check-out hour, though the hotel's day has turned. `exclude`: as
	in siu.availability.ready_rooms."""
	from kamra.business_date import booked_to_arrive_now
	from kamra.folio import audit_clock
	from kamra.no_show import _as_time
	from kamra.reservation_state import EXPECTED_STATUSES
	from kamra.siu.availability import left_out
	out = _as_time(frappe.db.get_value("Property", property, "checkout_time"))
	if out and audit_clock(property).time() >= out:
		return set()
	return {r.room for r in frappe.get_all(
		"Reservation",
		filters={"property": property, "status": ("in", EXPECTED_STATUSES), "source": "Website",
		         "room": ("is", "set"), "check_out_date": nowdate(), **left_out(exclude)},
		fields=["room", "source", "creation", "check_in_date"]) if booked_to_arrive_now(r)}


def overdue_rooms(property: str) -> set[str]:
	"""Rooms a guest is still checked in to after their departure date."""
	return set(frappe.get_all(
		"Reservation",
		filters={"property": property, "status": "Checked In",
		         "room": ("is", "set"),
		         "check_out_date": ("<", nowdate())},
		pluck="room"))


def _available_rooms_raw(property: str, room_type: str, check_in_date: str,
                         check_out_date: str, exclude=None):
	"""`exclude`: reservations left out of the count, a name or several."""
	# villa <-> room lockout: a booked whole villa takes its member rooms off
	# sale and any booked member room takes the villa off sale - the same
	# query validate_villa_lockout refuses a booking on
	from kamra.kamra.doctype.reservation.reservation import villa_lockout_conflict
	if villa_lockout_conflict(property, room_type, check_in_date, check_out_date, exclude=exclude):
		return []
	names = [exclude] if isinstance(exclude, str) else list(exclude or [])
	return frappe.db.sql(
		"""
		SELECT r.name, r.room_number, r.housekeeping_status
		FROM `tabRoom` r
		WHERE r.property = %(property)s
		  AND r.room_type = %(room_type)s
		  AND r.housekeeping_status != 'Out of Order'
		  AND NOT EXISTS (
			SELECT 1 FROM `tabReservation` b
			WHERE b.room = r.name
			  AND b.status IN %(live)s
			  AND b.name NOT IN %(exclude)s
			  AND b.check_in_date < GREATEST(%(check_out)s,
			                                 DATE_ADD(%(check_in)s, INTERVAL 1 DAY))
			  AND GREATEST(b.check_out_date,
			               DATE_ADD(b.check_in_date, INTERVAL 1 DAY)) > %(check_in)s
		  )
		  AND NOT EXISTS (
			SELECT 1 FROM `tabRoom Block` k
			WHERE k.room = r.name
			  AND k.block_status = 'Active'
			  AND k.from_date < GREATEST(%(check_out)s,
			                             DATE_ADD(%(check_in)s, INTERVAL 1 DAY))
			  AND k.to_date > %(check_in)s
		  )
		ORDER BY r.room_number
		""",
		{
			"property": property,
			"room_type": room_type,
			"check_in": check_in_date,
			"check_out": check_out_date,
			"live": LIVE_STATUSES,
			"exclude": tuple(names) or ("",),
		},
		as_dict=True,
	)


@frappe.whitelist()
@require_perm("Room Block", "manage_blocks")
def room_blocks(property: str, active_only: int = 1):
	"""Rooms held out of sale (house use, VIP, maintenance)."""
	filters = {"property": property}
	if int(active_only or 0):
		filters["block_status"] = "Active"
	rows = frappe.get_all(
		"Room Block", filters=filters,
		fields=["name", "room", "reason", "from_date", "to_date",
		        "block_status", "note", "released_by", "released_on"],
		order_by="from_date asc",
	)
	nums = {r.name: r.room_number for r in frappe.get_all(
		"Room", filters={"property": property},
		fields=["name", "room_number"])}
	for r in rows:
		r["room_number"] = nums.get(r.room, r.room)
	return rows


@frappe.whitelist(methods=["POST"])
@require_perm("Room Block", "manage_blocks")
@retry_lost_race(turn=asked_property)
def create_room_block(property: str, room: str, from_date: str,
                      to_date: str, reason: str = "House Use",
                      note: str | None = None):
	"""Hold a room out of sale for a date range. Refused if the room is
	already booked in that window (move the guest first)."""
	doc = frappe.get_doc({
		"doctype": "Room Block",
		"property": property,
		"room": room,
		"from_date": from_date,
		"to_date": to_date,
		"reason": reason,
		"note": note or None,
		"block_status": "Active",
	})
	doc.insert(ignore_permissions=True)
	from kamra.savings import log_action
	log_action("room_block", "Room Block", doc.name, property,
	           rationale=f"{reason}: {room} {from_date}→{to_date}")
	return {"name": doc.name}


@frappe.whitelist(methods=["POST"])
@require_perm("Room Block", "manage_blocks", scope={"name": "Room Block"})
@retry_lost_race(turn=property_of("Room Block", "name"))
def release_room_block(name: str):
	"""Free a held room before its end date (the room returns to sale)."""
	doc = frappe.get_doc("Room Block", name)
	doc.block_status = "Released"
	doc.released_by = frappe.session.user
	doc.released_on = frappe.utils.now_datetime()
	doc.save(ignore_permissions=True)
	from kamra.savings import log_action
	log_action("room_unblock", "Room Block", doc.name, doc.property,
	           rationale=f"released {doc.room}")
	return {"name": doc.name, "block_status": "Released"}


@frappe.whitelist()
@require_perm("Cashier Session", "use_pin")
def cashier_pin_status(property: str):
	"""Does this property demand a PIN on money actions, and does the
	signed-in user have one set yet? Includes unlock / lockout state."""
	from kamra.authz import cashier_unlock_status
	return cashier_unlock_status(property)


@frappe.whitelist(methods=["POST"])
@require_perm("Cashier Session", "use_pin")
def set_cashier_pin(pin: str, current_pin: str | None = None):
	"""Set or change your own cashier PIN (4-8 digits). Changing an existing
	PIN needs the current one — unless must_reset was set by an admin."""
	pin = str(pin or "").strip()
	if not pin.isdigit() or not (4 <= len(pin) <= 8):
		frappe.throw(_("The PIN must be 4 to 8 digits."))
	user = frappe.session.user
	if frappe.db.exists("Cashier PIN", user):
		doc = frappe.get_doc("Cashier PIN", user)
		if not doc.get("must_reset"):
			if not current_pin:
				frappe.throw(_("Your current PIN is needed to change it."))
			# counted like any PIN check, so this is no way round the lockout
			from kamra.authz import _check_user_pin
			_check_user_pin(user, current_pin, None)
			doc = frappe.get_doc("Cashier PIN", user)  # the check may have saved it
		doc.pin = pin
		doc.must_reset = 0
		doc.pin_attempts = 0
		doc.locked_until = None
		doc.save(ignore_permissions=True)
	else:
		frappe.get_doc({"doctype": "Cashier PIN", "user": user,
		                "pin": pin, "must_reset": 0}).insert(
			ignore_permissions=True)
	frappe.cache.delete_value(f"kamra_cashier_unlock:{user}")
	frappe.cache.delete_value(f"kamra_supervisor_pin_fails:{user}")
	frappe.db.commit()  # nosemgrep: frappe-manual-commit -- persists the completed operation before returning to an external/public caller; reviewed as intentional
	return {"ok": True}


@frappe.whitelist(methods=["POST"])
@require_perm("Cashier Session", "configure")
def reset_cashier_pin(user: str):
	"""Admin reset: wipe the user's PIN and force re-enrollment."""
	if not user:
		frappe.throw(_("user is required."))
	if frappe.db.exists("Cashier PIN", user):
		frappe.delete_doc("Cashier PIN", user, ignore_permissions=True,
		                  force=True)
	# Leave a must_reset stub so status can surface the flag, OR just
	# rely on PIN_NOT_SET. Create a stub with must_reset for clarity.
	frappe.get_doc({
		"doctype": "Cashier PIN",
		"user": user,
		"pin": "0000",  # replaced on enroll; blocked by must_reset
		"must_reset": 1,
		"pin_attempts": 0,
	}).insert(ignore_permissions=True)
	frappe.cache.delete_value(f"kamra_cashier_unlock:{user}")
	frappe.cache.delete_value(f"kamra_supervisor_pin_fails:{user}")
	try:
		from kamra.savings import log_action
		log_action("reset_cashier_pin", "Cashier PIN", user, None,
		           rationale=f"PIN reset for {user} by {frappe.session.user}")
	except Exception:
		# the reset itself succeeded; losing its audit line must be visible
		frappe.log_error(title="Cashier PIN reset: action log write failed",
		                 message=frappe.get_traceback(with_context=False))
	frappe.db.commit()  # nosemgrep: frappe-manual-commit -- persists the completed operation before returning to an external/public caller; reviewed as intentional
	return {"ok": True, "user": user, "must_reset": True}


@frappe.whitelist(methods=["POST"])
@require_perm("Cashier Session", "use_pin")
def verify_cashier_pin(property: str, pin: str):
	"""PinPad unlock: validate PIN and open a 15-minute sliding window."""
	from kamra.authz import unlock_cashier_session
	return unlock_cashier_session(property, pin)


# ---------------------------------------------------------------------------
# MICE: group room blocks + pickup (Group Rooms Control)
# ---------------------------------------------------------------------------

def _stay_rules_broken(property: str, room_type: str, check_in_date, check_out_date) -> list[str]:
	"""Why these dates are not for sale as they are: a minimum stay (the
	property's, a season's, a stay restriction's) or a closed date."""
	from frappe.utils import date_diff

	from kamra.kamra.doctype.reservation.reservation import _closed_stay_rules
	from kamra.pricing import stay_restriction_error, stay_season_rules
	nights = date_diff(check_out_date, check_in_date)
	if nights <= 0:
		return []
	rules = stay_season_rules(property, check_in_date, check_out_date, room_type)
	need = max(rules["minimum_nights"], cint(frappe.db.get_value("Property", property, "minimum_nights")))
	out = []
	if nights < need:
		season = rules["season"] if rules["minimum_nights"] == need and rules["minimum_rule"] == rules["season"] else None
		out.append(_("{0} needs a stay of at least {1} nights.").format(season, need) if season
		           else _("These dates need a stay of at least {0} nights.").format(need))
	out += _closed_stay_rules(rules, nights, check_in_date, check_out_date)
	restriction = stay_restriction_error(property, room_type, None, check_in_date, check_out_date)
	return [*out, restriction] if restriction else out


def _block_prices(property: str, check_in_date: str, check_out_date: str,
                  blocks) -> dict:
	"""What a room block costs: per room type, its rooms per night × the
	night's rate (the group rate when set, else the rate-card price for 2
	adults, room only) plus room tax. The same numbers drive the booking
	screen, the group's totals and the quotation. A closed date or a minimum
	stay does not change the price of the nights: it is told in `notes`, for
	the desk. A type with a night without a price has none here (`no_price`)
	and says so too."""
	from kamra.booking_refs import resolve_room_type
	from kamra.group_blocks import group_nights, parse_nightly
	from kamra.pricing import NightWithoutPrice, quote
	nights = group_nights(check_in_date, check_out_date)
	rows, notes, before, tax, levy = [], [], 0.0, 0.0, 0.0
	for b in blocks or []:
		rt = resolve_room_type(property, b.get("room_type"))
		nightly = parse_nightly(b.get("nightly_counts") or b.get("nightly"))
		flat = cint(b.get("rooms_blocked"))
		counts = {d: nightly.get(d, flat) if nightly else flat for d in nights}
		if not any(counts.values()):
			continue
		rate = flt(b.get("block_rate"))
		rt_doc = frappe.get_cached_doc("Room Type", rt)
		notes += [f"{rt_doc.room_type_name}: {why}"
		          for why in _stay_rules_broken(property, rt, check_in_date, check_out_date)]
		try:
			q = quote(property, rt, check_in_date, check_out_date,
			          min(2, cint(rt_doc.adults_capacity) or 2), 0, agreed_rate=rate,
			          check_restrictions=False)
		except NightWithoutPrice as exc:
			frappe.clear_last_message()  # told in the notes, not as an error of the screen
			notes.append(str(exc))
			q = None
		per = {str(getdate(n["date"])): float(n["rate"]) for n in q["nightly"]} if q else {}
		room_total = sum(per.values())
		# levy and tax per unit of room rate, as the engine worked them out
		levy_share = flt(q.get("room_levy")) / room_total if room_total else 0
		tax_share = (flt(q["amount_after_tax"]) - room_total - flt(q.get("room_levy"))) \
			/ room_total if room_total else 0
		row_before = sum(n * per.get(d, 0) for d, n in counts.items())
		row_tax = row_before * tax_share
		row_levy = row_before * levy_share
		room_nights = sum(counts.values())
		rows.append({
			"room_type": rt, "room_type_name": rt_doc.room_type_name,
			"rooms": max(counts.values()), "nightly": counts if nightly else {},
			"room_nights": room_nights, "group_rate": rate > 0, "no_price": q is None,
			"rate": round(row_before / room_nights, 2) if room_nights else 0,
			"before_tax": round(row_before, 2), "tax": round(row_tax, 2),
			"levy": round(row_levy, 2),
			"total": round(row_before + row_tax + row_levy, 2),
		})
		before += row_before
		tax += row_tax
		levy += row_levy
	return {"rows": rows, "notes": notes, "nights": len(nights), "before_tax": round(before, 2),
	        "tax": round(tax, 2), "levy": round(levy, 2),
	        "total": round(before + tax + levy, 2)}


def _group_prices(gb) -> dict:
	"""_block_prices of a saved group: each booked room on its own row at the
	price it was saved for, never priced again (the free rooms, the season or
	the group's own block may give another price by now), then the rooms the
	block still holds with no guest named, at today's. A room given back at the
	cutoff is no longer the group's. With no room booked, the block alone."""
	from kamra.folio import _stay_parts
	from kamra.group_blocks import effective_cutoff, group_nights, unpicked_by_night
	from kamra.reservation_state import LIVE_STATUSES
	nights = group_nights(gb.check_in_date, gb.check_out_date)
	# the ones unpicked_by_night takes off the block, so no room is told twice nor left out
	booked = frappe.get_all("Reservation", filters={
		"group_booking": gb.name, "status": ("in", [*LIVE_STATUSES, "Checked Out"])},
		pluck="name", order_by="creation asc, name asc")
	released = bool(booked) and (bool(gb.get("released_on")) or
	                             effective_cutoff(gb.cutoff_date, gb.check_in_date) < getdate(nowdate()))
	left = _block_prices(gb.property, str(gb.check_in_date), str(gb.check_out_date), [
		{"room_type": b.room_type, "rooms_blocked": b.rooms_blocked, "block_rate": b.block_rate,
		 "nightly_counts": unpicked_by_night(gb.name, b.room_type) if booked else b.get("nightly_counts")}
		for b in gb.blocks if not released])
	if not booked:
		return left
	rows = []
	for name in booked:
		res = frappe.get_doc("Reservation", name)
		stay = group_nights(res.check_in_date, res.check_out_date)
		total, tax = flt(res.amount_after_tax), flt(res.tax_amount)
		if not flt(res.amount_before_tax):
			# sold as a whole (a platform's total): the tax its nights hold
			parts = _stay_parts(res)
			gross = sum(base * (1 + gst / 100) for gst, base in parts.items())
			tax = total * (1 - sum(parts.values()) / gross) if gross else 0.0
		total, tax = round(total, 2), round(tax, 2)
		rows.append({
			"room_type": res.room_type,
			"room_type_name": frappe.get_cached_value("Room Type", res.room_type, "room_type_name"),
			"guest_name": res.guest_name,
			"meal_plan_name": res.meal_plan and frappe.db.get_value("Meal Plan", res.meal_plan, "label"),
			"rooms": 1, "nightly": {} if stay == nights else dict.fromkeys(stay, 1),
			"room_nights": len(stay), "group_rate": flt(res.get("agreed_rate")) > 0, "no_price": False,
			"rate": round((total - tax) / len(stay), 2),
			"before_tax": round(total - tax, 2), "tax": tax, "levy": 0.0, "total": total,
		})
	# an even block left is told as a flat count, as before booking
	for r in left["rows"]:
		if len(set(r["nightly"].values())) == 1:
			r["nightly"] = {}
	return {**left, "rows": rows + left["rows"],
	        **{k: round(left[k] + sum(r[k] for r in rows), 2) for k in ("before_tax", "tax", "levy", "total")}}


@frappe.whitelist()
@require_perm("Group Booking", "manage_group")
def group_price_preview(property: str, check_in_date: str, check_out_date: str,
                        blocks):
	"""The price of a block before it is booked (New group booking)."""
	from kamra.crs import assert_property_access
	assert_property_access(property)
	assert_stay_length(check_in_date, check_out_date)
	blocks = frappe.parse_json(blocks) if isinstance(blocks, str) else blocks
	return {**_block_prices(property, check_in_date, check_out_date, blocks),
	        "can_set_rate": _can_set_rate()}


@frappe.whitelist()
@require_perm("Group Booking", "manage_group")
def group_quotation(group_booking: str):
	"""The group's quotation / proforma: the hotel, the group, its rooms (per
	type and night before they are booked, each at what it was saved for
	after) with the rate and tax, the total, the deposit asked and the terms
	(cutoff, allowed shortfall, who pays). Nothing is posted."""
	from kamra.crs import assert_property_access
	from kamra.group_blocks import effective_cutoff
	gb = frappe.get_doc("Group Booking", group_booking)
	assert_property_access(gb.property)
	prop = frappe.get_doc("Property", gb.property)
	from kamra.localization import pack_for
	ctx = pack_for(gb.property).invoice_context(prop) or {}
	prices = _group_prices(gb)
	if any(r["no_price"] for r in prices["rows"]):
		# a quotation is never handed out with a room type left out of its total
		frappe.throw(" ".join(prices["notes"]), title=_("Night without a price"))
	contact = None
	if gb.get("master_reservation"):
		contact = frappe.db.get_value("Reservation", gb.master_reservation, "guest_name")
	return {
		"property": {
			"property_name": prop.property_name, "logo_url": prop.get("logo_url"),
			"address": ", ".join(x for x in (prop.get("address_line"), prop.get("city"),
			                                 prop.get("state"), prop.get("pincode")) if x),
			"phone": prop.get("phone"), "email": prop.get("email"),
			"website": prop.get("website"), "tax_id": prop.get("gstin"),
			"tax_id_label": ctx.get("tax_id_label") or "Tax ID",
			"tax_label": ctx.get("tax_label") or "Tax",
			"currency": prop.get("currency"),
		},
		"group": {
			"name": gb.name, "group_name": gb.group_name, "group_type": gb.get("group_type"),
			"status": gb.status, "company": gb.company and frappe.db.get_value(
				"Corporate Account", gb.company, "company_name") or gb.company,
			"contact": contact, "master_pays": gb.get("master_pays"),
			"check_in_date": str(gb.check_in_date), "check_out_date": str(gb.check_out_date),
			"cutoff_date": str(effective_cutoff(gb.cutoff_date, gb.check_in_date)),
			"attrition_pct": flt(gb.get("attrition_pct")),
			"deposit_due": flt(gb.get("deposit_due")),
		},
		"prices": prices,
		"issued_on": nowdate(),
	}


def _on_company_credit(folios: list) -> dict:
	"""Of these bills: `taken`, the payments that are only a transfer to a
	company's account; `cleared`, what the companies have paid of them since;
	`owed`, what each still owes: [{"company", "amount"}]."""
	args = {"f": folios or [""]}
	taken = flt(frappe.db.sql(
		"""SELECT SUM(amount) FROM `tabFolio Payment`
		   WHERE parenttype = 'Folio' AND parent IN %(f)s AND mode = 'Company Credit'""", args)[0][0])
	billed = frappe.db.sql(
		"""SELECT a.company, SUM(c.debit - c.credit) FROM `tabCity Ledger Entry` c
		   JOIN `tabCity Ledger Account` a ON a.name = c.account
		   WHERE c.folio IN %(f)s AND c.kind != 'Payment' GROUP BY a.company ORDER BY a.company""", args)
	# a company's payment is applied to each bill on that bill's ledger (ledger.city_ledger_open_folios)
	cleared = dict(frappe.db.sql(
		"""SELECT a.company, SUM(e.credit - e.debit) FROM `tabFolio Ledger Entry` e
		   JOIN `tabCity Ledger Entry` c ON c.name = e.source_name
		   JOIN `tabCity Ledger Account` a ON a.name = c.account
		   WHERE e.source_doctype = 'City Ledger Entry' AND e.folio IN %(f)s GROUP BY a.company""", args))
	owed = [{"company": company, "amount": round(flt(amount) - flt(cleared.get(company)), 2)}
	        for company, amount in billed]
	return {"taken": taken, "cleared": sum(flt(x) for x in cleared.values()),
	        "owed": [r for r in owed if r["amount"] >= 0.01]}


def _group_money(gb, rooming: list) -> dict:
	"""The group's room money: what its rooms are worth (its quotation's total), what the named
	rooms are booked at, the advance on the group bill, everything paid so
	far on the group's bills (`on_credit` apart: what was sent to a company's
	account), and what is still to pay - the open balances on those bills,
	plus the booked room nights not charged yet."""
	live = [r for r in rooming if r.status in ("Confirmed", "Pending Payment", "Checked In", "Checked Out")]
	booked = sum(flt(r.amount_after_tax) for r in live)
	group_folios = frappe.get_all(
		"Folio", filters={"group_booking": gb.name, "folio_type": "Group"},
		fields=["name", "payments_total", "balance"])
	member_folios = frappe.get_all(
		"Folio", filters={"reservation": ("in", [r.name for r in live] or [""]),
		                  "folio_type": ("!=", "Group")},
		fields=["name", "payments_total", "balance"])
	folios = [f.name for f in group_folios + member_folios]
	posted = flt(frappe.db.sql(
		"""SELECT COALESCE(SUM(total), 0) FROM `tabFolio Charge`
		   WHERE parent IN %(f)s AND charge_type IN ('Room', 'Meal Plan', 'Room Levy', 'Extra Guests')""",
		{"f": folios or [""]})[0][0])
	open_balances = sum(flt(f.balance) for f in group_folios + member_folios)
	# the advance alone: a settlement on the same bill is not a deposit
	deposits = flt(frappe.db.sql(
		"""SELECT COALESCE(SUM(amount), 0) FROM `tabFolio Payment`
		   WHERE parent IN %(f)s AND payment_kind = 'Advance'""",
		{"f": [f.name for f in group_folios] or [""]})[0][0])
	# what a bill sent to a company's account holds as paid is owed until the company pays it
	credit = _on_company_credit(folios)
	paid = sum(flt(f.payments_total) for f in group_folios + member_folios) - credit["taken"] + credit["cleared"]
	return {"block_value": _group_prices(gb)["total"], "booked": round(booked, 2),
	        "deposits": round(deposits, 2), "paid": round(paid, 2), "on_credit": credit["owed"],
	        "deposit_due": flt(gb.get("deposit_due")),
	        "due": round(max(0.0, open_balances + max(0.0, booked - posted)), 2)}


def _group_attrition(gb, prices: dict) -> dict:
	"""How much of the block the group has picked up, in room-nights, and
	the fee its allowed shortfall (attrition %) permits for the rest."""
	from kamra.group_blocks import effective_cutoff, unpicked_by_night
	blocked = sum(r["room_nights"] for r in prices["rows"])
	held = sum(sum(unpicked_by_night(gb.name, r["room_type"]).values())
	           for r in prices["rows"])
	picked = max(0, blocked - held)
	allowed = flt(gb.get("attrition_pct"))
	short = max(0.0, blocked * (1 - allowed / 100) - picked)
	per_rn = prices["total"] / blocked if blocked else 0
	days = (effective_cutoff(gb.cutoff_date, gb.check_in_date) - getdate(nowdate())).days
	pct = round(picked / blocked * 100, 1) if blocked else 100.0
	return {"blocked_room_nights": blocked, "picked_room_nights": picked,
	        "pickup_pct": pct, "allowed_pct": allowed,
	        "shortfall_room_nights": round(short, 1),
	        "fee_estimate": round(short * per_rn, 2),
	        "days_to_cutoff": days,
	        # a warning matters until the group arrives, not after it has stayed
	        "warn": bool(blocked) and gb.status == "Confirmed"
	        and getdate(nowdate()) <= getdate(gb.check_in_date)
	        and pct < 100 - allowed and days <= 7}


@frappe.whitelist()
@require_perm("Group Booking", "manage_group")
def group_detail(group_booking: str):
	"""Everything Group Rooms Control needs: the block, per-type pickup,
	the rooming list, the tied event and the master folio."""
	from kamra.group_blocks import _unpicked, effective_cutoff, parse_nightly
	from kamra.group_deposit import pays_rooms
	gb = frappe.get_doc("Group Booking", group_booking)
	released_on = frappe.db.get_value("Group Booking", gb.name, "released_on") \
		if frappe.db.has_column("Group Booking", "released_on") else None
	pickup = []
	for b in gb.blocks:
		picked = frappe.db.count("Reservation", {
			"group_booking": gb.name, "room_type": b.room_type,
			"status": ("in", ["Confirmed", "Pending Payment", "Checked In", "Checked Out"])})
		pickup.append({
			"room_type": b.room_type,
			"rooms_blocked": b.rooms_blocked,
			"block_rate": b.block_rate,
			"nightly_counts": parse_nightly(b.get("nightly_counts")),
			"picked_up": picked,
			"remaining": _unpicked(gb.name, b.room_type),
			"rooms_released": int(b.get("rooms_released") or 0) if released_on else 0,
		})
	prices = _block_prices(gb.property, str(gb.check_in_date), str(gb.check_out_date), [
		{"room_type": b.room_type, "rooms_blocked": b.rooms_blocked,
		 "block_rate": b.block_rate, "nightly_counts": b.get("nightly_counts")}
		for b in gb.blocks])
	rooming = frappe.get_all(
		"Reservation",
		filters={"group_booking": gb.name},
		fields=["name", "guest", "guest_name", "room_type", "room", "status",
		        "check_in_date", "check_out_date", "pays_own_charges", "amount_after_tax"],
		order_by="creation asc")
	numbers = dict(frappe.get_all(
		"Room", filters={"name": ("in", [r.room for r in rooming if r.room])},
		fields=["name", "room_number"], as_list=True)) if rooming else {}
	phones = dict(frappe.get_all(
		"Guest", filters={"name": ("in", [r.guest for r in rooming] or [""])},
		fields=["name", "phone"], as_list=True))
	# each room's own bill (extras, and the room when it pays its own):
	# what that guest still owes at check-out
	own = {}
	for f in frappe.get_all("Folio", filters={
			"reservation": ("in", [r.name for r in rooming] or [""]),
			"folio_type": ("!=", "Group")}, fields=["reservation", "balance"]):
		own[f.reservation] = own.get(f.reservation, 0) + flt(f.balance)
	type_names = dict(frappe.get_all(
		"Room Type", filters={"property": gb.property},
		fields=["name", "room_type_name"], as_list=True))
	for p in pickup:
		p["room_type_name"] = type_names.get(p["room_type"], p["room_type"])
	for r in rooming:
		r["room_number"] = numbers.get(r.room)
		r["is_master"] = r.name == gb.get("master_reservation")
		r["phone"] = phones.get(r.guest)
		r["room_type_name"] = type_names.get(r.room_type, r.room_type)
		r["own_balance"] = round(own.get(r.name, 0), 2)
		r["amount"] = flt(r.amount_after_tax)
	event = None
	if gb.get("event"):
		event = frappe.db.get_value(
			"Venue Booking", gb.event,
			["name", "venue", "event_type", "event_date", "status",
			 "attendees", "quoted_amount"], as_dict=True)
	bill = frappe.get_all(
		"Folio", filters={"group_booking": gb.name, "folio_type": "Group"},
		fields=["name", "status", "balance"], order_by="creation desc", limit=1)
	bill = bill[0] if bill else None
	master = bill.name if bill else None
	# the rooms the group has: per type, the block or the live bookings,
	# whichever is more (a group booked straight off create_group_booking
	# has no block at all, only its reservations)
	per_type = {b.room_type: int(b.rooms_blocked or 0) for b in gb.blocks}
	live = {}
	for r in rooming:
		if r.status in ("Confirmed", "Pending Payment", "Checked In", "Checked Out"):
			live[r.room_type] = live.get(r.room_type, 0) + 1
	rooms_total = sum(max(per_type.get(t, 0), live.get(t, 0))
	                  for t in set(per_type) | set(live))
	from kamra.business_date import get_business_date
	return {
		"business_date": get_business_date(gb.property),
		"group": {
			"rooms_total": rooms_total,
			"name": gb.name, "group_name": gb.group_name,
			"company": gb.company, "status": gb.status,
			"group_type": gb.get("group_type"),
			"master_reservation": gb.get("master_reservation"),
			"master_pays": gb.get("master_pays"),
			"bill_pays_rooms": pays_rooms(gb.name),
			**_what_the_company_pays(gb.company, gb.property),
			"in_house": sum(1 for r in rooming if r.status == "Checked In"),
			"check_in_date": str(gb.check_in_date),
			"check_out_date": str(gb.check_out_date),
			"cutoff_date": str(gb.cutoff_date) if gb.cutoff_date else None,
			"released_on": str(released_on) if released_on else None,
			"holds_inventory": gb.status == "Confirmed" and not released_on
			and effective_cutoff(gb.cutoff_date, gb.check_in_date)
			>= getdate(nowdate()),
			"notes": gb.notes,
			"attrition_pct": flt(gb.get("attrition_pct")),
			"deposit_due": flt(gb.get("deposit_due")),
		},
		"pickup": pickup,
		"money": _group_money(gb, rooming),
		"attrition": _group_attrition(gb, prices),
		"room_types": [{"name": k, "room_type_name": v} for k, v in type_names.items()],
		"can_set_rate": _can_set_rate(),
		"rooming_list": rooming,
		"event": event,
		"master_folio": master,
		"master_folio_status": bill.status if bill else None,
		"master_folio_balance": round(flt(bill.balance), 2) if bill else 0,
		# what its company takes of it on credit: the rest is collected first (settle_group_bill)
		"master_folio_company_part": _company_part_of_bill(master),
	}


def _group_rooms(group_booking: str, reservations, statuses: tuple) -> list:
	"""The group's reservations in `statuses`: the ones picked on the
	rooming list, or every room when nothing is picked."""
	from kamra.crs import assert_property_access
	assert_property_access(
		frappe.db.get_value("Group Booking", group_booking, "property"))
	if isinstance(reservations, str):
		reservations = json.loads(reservations) if reservations.strip() else []
	filters = {"group_booking": group_booking, "status": ("in", statuses)}
	if reservations:
		filters["name"] = ("in", list(reservations))
	return frappe.get_all(
		"Reservation", filters=filters,
		fields=["name", "room", "status", "check_in_date", "check_out_date"],
		order_by="creation asc")


def _each_room(rows: list, fn) -> dict:
	"""Run `fn` on every room in its own savepoint, so one bad room is
	rolled back and reported without stopping the rest."""
	results = []
	for i, r in enumerate(rows):
		sp = f"kamra_group_room_{i}"
		frappe.db.savepoint(sp)
		try:
			results.append({"reservation": r.name, **(fn(r) or {})})
		except LOST:
			raise  # the whole transaction is gone, the rooms before this one included
		except Exception as e:
			frappe.db.rollback(save_point=sp)
			frappe.clear_messages()
			results.append({"reservation": r.name, "error": str(e)})
	return {"results": results}


BULK_MAX = 100


@frappe.whitelist(methods=["POST"])
@require_roles("Front Desk", "Night Auditor", "Kamra Agent")
@retry_lost_race(turn=lambda action, reservations, *a, **k: stay_property(
	next(iter(frappe.parse_json(reservations) or []), "")))
def bulk_stays(action: str, reservations, reason: str = "Guest request"):
	"""Check in, check out or cancel several stays at once (a group, a busy
	morning). Each stay goes through the same call as one at a time -
	check_in, check_out (settled first, as its sheet does), cancel_reservation -
	with its own roles, property scope and checks, in its own savepoint: one that fails is rolled back
	and reported with why, and the rest go on. Returns
	{"results": [{"reservation", "done": 1, ...} | {"reservation", "error"}]}."""
	from kamra.checkout import settle_and_check_out
	fns = {
		"check_in": lambda r: check_in(reservation=r.name),
		"check_out": lambda r: settle_and_check_out(r.name),
		"cancel": lambda r: cancel_reservation(reservation=r.name, reason=reason),
	}
	if action not in fns:
		frappe.throw(_("Pick check in, check out or cancel."))
	if isinstance(reservations, str):
		reservations = frappe.parse_json(reservations)
	names = list(dict.fromkeys(n for n in (reservations or []) if n))
	if not names:
		frappe.throw(_("Pick at least one stay."))
	if len(names) > BULK_MAX:
		frappe.throw(_("Pick at most {0} stays at a time.").format(BULK_MAX))
	return _each_room([frappe._dict(name=n) for n in names],
	                  lambda r: {"done": 1, **(fns[action](r) or {})})


@frappe.whitelist(methods=["POST"])
@require_perm("Group Booking", "book_group")
@retry_lost_race(turn=property_of("Group Booking", "group_booking"))
def set_rooming_names(group_booking: str, names):
	"""Name the rooms of a group from the rooming list.
	`names` = [{"reservation": ..., "guest_name": ..., "phone": ...}, ...].
	Each named room gets its own guest profile (an existing one when the
	phone matches) and its open guest folio follows. Rows left blank or
	unchanged are skipped."""
	if isinstance(names, str):
		names = json.loads(names)
	wanted = {n.get("reservation"): n for n in names if n.get("reservation")}
	rows = _group_rooms(group_booking, list(wanted) or ["-"],
	                    ("Confirmed", "Pending Payment", "Checked In"))

	def rename(r):
		row = wanted[r.name]
		guest_name = (row.get("guest_name") or "").strip()
		phone = (row.get("phone") or "").strip() or None
		res = frappe.get_doc("Reservation", r.name)
		current_phone = frappe.db.get_value("Guest", res.guest, "phone")
		if not guest_name or (guest_name == res.guest_name
		                      and (not phone or phone == current_phone)):
			return {"unchanged": 1}
		guest = _guest_for_row(guest_name, phone, res.property)
		res.guest = guest
		res.guest_name = frappe.db.get_value("Guest", guest, "full_name")
		res.save(ignore_permissions=True)
		for folio in frappe.get_all(
				"Folio", filters={"reservation": res.name, "folio_type": "Guest",
				                  "status": "Open"}, pluck="name"):
			frappe.db.set_value("Folio", folio,
			                    {"guest": guest, "guest_name": res.guest_name})
		return {"guest": guest, "guest_name": res.guest_name}

	return _each_room(rows, rename)


def _assign_free_room(reservation: str) -> str | None:
	"""Put a confirmed stay with no room number into a free room of its
	type (the group's own held rooms count as free for it). An arrival due
	today only gets a room nobody is still checked in to."""
	res = frappe.get_doc("Reservation", reservation)
	if res.room:
		return res.room
	free = free_rooms(
		res.property, res.room_type, str(res.check_in_date),
		str(res.check_out_date), group_booking=res.get("group_booking"),
		ready_now=1)
	if not free:
		return None
	res.room = free[0]["name"]
	res.save(ignore_permissions=True)
	return res.room


@frappe.whitelist(methods=["POST"])
@require_perm("Group Booking", "book_group")
@retry_lost_race(turn=property_of("Group Booking", "group_booking"))
def group_assign_rooms(group_booking: str, reservations=None):
	"""Give every confirmed room of the group that has no room number a
	free room of its type (the picked ones, or all)."""
	def one(r):
		if r.room:
			return {"unchanged": 1}
		room = _assign_free_room(r.name)
		if not room:
			return {"skipped": "No free room of this type"}
		return {"assigned": 1,
		        "room_number": frappe.db.get_value("Room", room, "room_number")}

	return _each_room(
		_group_rooms(group_booking, reservations, ("Confirmed", "Pending Payment")), one)


@frappe.whitelist(methods=["POST"])
@require_perm("Group Booking", "book_group")
@retry_lost_race(turn=property_of("Group Booking", "group_booking"))
def group_cancel(group_booking: str, reservations=None,
                 reason: str = "Guest request", waive_fee: int = 0):
	"""Cancel the group's confirmed rooms (the picked ones, or all), each
	under the cancellation policy. When no active room is left the group
	itself is marked Cancelled - unless nothing was cancelled here, or a
	room has already stayed - and the channel manager hears of every night
	of its block, not only the nights a cancelled room covered."""
	out = _each_room(
		_group_rooms(group_booking, reservations, ("Confirmed", "Pending Payment")),
		lambda r: {"cancelled": 1, **(cancel_reservation(
			r.name, reason=reason, waive_fee=cint(waive_fee)) or {})})
	if any(x.get("cancelled") for x in out["results"]):
		_close_group_left_empty(group_booking)
	return out


# a room in one of these still stands, or has stayed: its group is not cancelled
_GROUP_STANDS = ("Confirmed", "Pending Payment", "Held", "Checked In", "Checked Out", "No Show")


def _close_group_left_empty(group_booking: str) -> None:
	"""The group is marked Cancelled once no room of it stands or has stayed."""
	if not group_booking or frappe.db.get_value("Group Booking", group_booking, "status") == "Cancelled" \
			or frappe.db.exists("Reservation", {"group_booking": group_booking, "status": ("in", _GROUP_STANDS)}):
		return
	# saved, not set: its doc_events queue the block's nights to the ARI
	# outbox (kamra.channel_ari). Whoever cancelled the room was allowed to,
	# so no more permission is asked than before.
	gb = frappe.get_doc("Group Booking", group_booking)
	gb.status = "Cancelled"
	gb.save(ignore_permissions=True)


def on_room_cancelled(doc, method=None) -> None:
	"""Reservation on_update: the last room of a group cancelled one by one (the
	reservation's own cancel, not group_cancel) leaves no group standing."""
	before = doc.get_doc_before_save()
	if doc.get("group_booking") and doc.status == "Cancelled" and before and before.status != "Cancelled":
		_close_group_left_empty(doc.group_booking)


@frappe.whitelist(methods=["POST"])
@require_perm("Group Booking", "book_group")
@retry_lost_race(turn=property_of("Group Booking", "group_booking"))
def group_amend_dates(group_booking: str, check_in_date: str,
                      check_out_date: str, reservations=None,
                      confirm_price: int = 0):
	"""Move the group's rooms (the picked ones, or all) to new dates. Each
	stay is re-quoted as amend_stay does, so pass confirm_price=1 once the
	desk has accepted that prices may change. A guest on their own nights
	keeps them relative to the group's arrival, inside the new dates.

	When every room moved, the group moves too: its rooms per night shift
	with it, and the rooms it still holds must be free on the new dates, or
	the whole change is refused."""
	import json as _json

	from kamra.crs import assert_property_access
	from kamra.group_blocks import _unpicked, effective_cutoff, group_nights, parse_nightly
	from kamra.payments import annul_outdated_links
	from kamra.siu.availability import free_to_sell
	gb = frappe.get_doc("Group Booking", group_booking)
	old_ci, old_co = getdate(gb.check_in_date), getdate(gb.check_out_date)
	assert_stay_length(check_in_date, check_out_date)
	new_ci, new_co = getdate(check_in_date), getdate(check_out_date)
	if new_co <= new_ci:
		frappe.throw(_("Departure must be after arrival."))
	shift = (new_ci - old_ci).days
	statuses = ("Confirmed", "Pending Payment", "Checked In")

	def one(r):
		ci, co = getdate(r.check_in_date), getdate(r.check_out_date)
		if (ci, co) == (old_ci, old_co):
			ci, co = new_ci, new_co
		else:
			ci = max(getdate(add_days(ci, shift)), new_ci)
			co = min(getdate(add_days(co, shift)), new_co)
			if ci >= co:
				frappe.throw(_("This guest's own nights fall outside the new dates."))
		doc = frappe.get_doc("Reservation", r.name)
		assert_property_access(doc.property)
		return {"amended": 1, **_amend_dates(
			doc, str(ci), str(co), confirm_price=cint(confirm_price), links="later")}

	def with_links(out):
		# last: the gateway cannot be rolled back, and the whole group can be
		notices = []
		for x in out["results"]:
			if x.get("amended"):
				notice = annul_outdated_links(frappe.get_doc("Reservation", x["reservation"]),
				                              x["previous_amount"])["notice"]
				x["link_notice"] = None
				notices += [f"{x['reservation']}: {notice}"] if notice else []
		return {**out, "link_notice": "\n".join(notices) or None}

	sp = "kamra_group_amend"
	frappe.db.savepoint(sp)
	every_room = {r.name for r in _group_rooms(group_booking, None, statuses)}
	out = _each_room(_group_rooms(group_booking, reservations, statuses), one)
	if not every_room <= {x["reservation"] for x in out["results"] if x.get("amended")}:
		return with_links(out)

	old_nights = group_nights(old_ci, old_co)
	new_nights = group_nights(new_ci, new_co)
	for b in gb.blocks:
		nightly = parse_nightly(b.get("nightly_counts"))
		if nightly:
			by_position = [nightly.get(d, b.rooms_blocked) for d in old_nights]
			moved = {d: by_position[i] if i < len(by_position) else b.rooms_blocked
			         for i, d in enumerate(new_nights)}
			b.nightly_counts = _json.dumps(moved)
			b.rooms_blocked = max(moved.values())
	gb.check_in_date, gb.check_out_date = str(new_ci), str(new_co)
	gb.save(ignore_permissions=True)
	if gb.status == "Confirmed" and not gb.get("released_on") \
			and effective_cutoff(gb.cutoff_date, new_ci) >= getdate(nowdate()):
		from kamra.notifications import room_type_name
		short = []
		for b in gb.blocks:
			held = _unpicked(gb.name, b.room_type)
			free = free_to_sell(gb.property, b.room_type, str(new_ci), str(new_co),
			                    for_group=gb.name) if held else 0
			if held > free:
				short.append(_("{0}: {1} kept, {2} free").format(room_type_name(b.room_type), held, free))
		if short:
			frappe.db.rollback(save_point=sp)
			frappe.clear_messages()
			frappe.throw(_("The rooms kept for this group are not free on those dates. {0}")
			             .format("; ".join(short)))
	return with_links(out)


@frappe.whitelist(methods=["POST"])
@require_perm("Group Booking", "book_group")
@retry_lost_race(turn=property_of("Group Booking", "group_booking"))
def group_check_in(group_booking: str, reservations=None):
	"""Check in a group's arrivals in one go. Rooms still unassigned get
	the same suggestion the tape chart makes; then each stay goes through
	check_in, the same call as a single check-in. One stay that cannot go
	in (no free room) does not stop the rest. IDs, deposits and the
	registration card stay open per room to finish later, as with any
	check-in. `reservations` limits it to some of the group."""
	from kamra.allocation import give_rooms, suggest_allocation
	from kamra.business_date import get_business_date

	gb = frappe.get_doc("Group Booking", group_booking)
	today = get_business_date(gb.property)
	filters = {"group_booking": gb.name, "status": "Confirmed",
	           "check_in_date": ("<=", today)}
	if reservations:
		if isinstance(reservations, str):
			reservations = frappe.parse_json(reservations)
		filters["name"] = ("in", list(reservations))
	arrivals = frappe.get_all("Reservation", filters=filters,
	                          fields=["name", "guest_name", "room", "check_in_date"],
	                          order_by="creation asc")
	mine = {a.name: str(a.check_in_date) for a in arrivals if not a.room}
	# suggestions are per arrival date: a late arrival from yesterday too
	for day in sorted(set(mine.values())):
		plan = suggest_allocation(gb.property, day)
		pairs = [{"reservation": p["reservation"], "room": p["suggested_room"]}
		         for p in plan["proposals"] if p["reservation"] in mine]
		if pairs:
			give_rooms(gb.property, pairs)
	from kamra.localization import guest_residence, pack_for
	pack = pack_for(gb.property)
	checked_in, skipped, to_finish, needs_document_country = [], [], 0, []
	for a in arrivals:
		sp = f"gci_{len(checked_in) + len(skipped)}"
		frappe.db.savepoint(sp)
		try:
			out = check_in(a.name)
		except LOST:
			raise  # the whole transaction is gone, the rooms before this one included
		except Exception as e:
			frappe.db.rollback(save_point=sp)
			frappe.clear_messages()
			skipped.append({"reservation": a.name, "guest_name": a.guest_name,
			                "reason": str(e) or "Could not check in"})
			# where the country of the ID document decides the tax (Uruguay), the desk is
			# asked for it per guest and the group check-in is tried again for those (HR-479)
			r = guest_residence(pack, a.name)
			if r and r.get("missing"):
				needs_document_country.append({
					"reservation": a.name, "guest_name": a.guest_name,
					"declared": r.get("declared"), "home_country": r.get("home_country")})
			continue
		pending = out.get("pending_backfill") or []
		to_finish += 1 if pending else 0
		checked_in.append({"reservation": a.name, "guest_name": a.guest_name,
		                   "room": out.get("room"), "keys": out.get("keys"),
		                   "pending": [p["title"] for p in pending]})
	# guests whose stay carries tax only because the photo of their ID is missing
	photo_missing = [x["guest_name"] or x["reservation"] for x in checked_in
	                 if (guest_residence(pack, x["reservation"]) or {}).get("photo_missing_tax")]
	# the same rows in the per-room shape the other group actions return
	results = [{"reservation": x["reservation"], "checked_in": 1} for x in checked_in] \
		+ [{"reservation": x["reservation"], "skipped": x["reason"]} for x in skipped]
	return {"checked_in": checked_in, "skipped": skipped, "to_finish": to_finish,
	        "photo_missing": photo_missing, "needs_document_country": needs_document_country,
	        "business_date": today, "results": results}


@frappe.whitelist(methods=["POST"])
@require_perm("Group Booking", "manage_group")
@retry_lost_race(turn=property_of("Group Booking", "group_booking"))
def save_group_blocks(group_booking: str, blocks, cutoff_date: str | None = None,
                      status: str | None = None, attrition_pct: float | None = None,
                      deposit_due: float | None = None):
	"""Set the room block (list of {room_type, rooms_blocked, block_rate,
	nightly_counts}) and optionally the cutoff/status, allowed shortfall %
	and deposit due. Confirmed blocks hold inventory. A row sent without
	nightly_counts keeps its rooms per night while its Rooms Blocked is
	unchanged; a new Rooms Blocked makes every night that number."""
	import json as _json

	from kamra.group_blocks import parse_nightly
	if isinstance(blocks, str):
		blocks = frappe.parse_json(blocks)
	gb = frappe.get_doc("Group Booking", group_booking)
	before = {b.room_type: b for b in gb.blocks}
	gb.blocks = []
	for b in blocks or []:
		if not b.get("room_type") or not int(b.get("rooms_blocked") or 0):
			continue
		was = before.get(b["room_type"])
		if flt(b.get("block_rate")) != flt(was.block_rate if was else 0) and not _can_set_rate():
			# the block rate is billed, so changing it is a rate decision
			frappe.throw(_("Only a Revenue Manager or Hotel Admin can change a group rate."),
			             frappe.PermissionError)
		nightly = parse_nightly(b.get("nightly_counts"))
		old = before.get(b["room_type"])
		if not nightly and old and old.get("nightly_counts") \
				and int(old.rooms_blocked) == int(b["rooms_blocked"]):
			nightly = parse_nightly(old.nightly_counts)
		gb.append("blocks", {
			"room_type": b["room_type"],
			"rooms_blocked": max(nightly.values()) if nightly else int(b["rooms_blocked"]),
			"block_rate": float(b.get("block_rate") or 0),
			"nightly_counts": _json.dumps(nightly) if nightly else None,
		})
	if attrition_pct is not None:
		gb.attrition_pct = flt(attrition_pct)
	if deposit_due is not None:
		gb.deposit_due = flt(deposit_due)
	if cutoff_date is not None:
		gb.cutoff_date = cutoff_date or None
		# a cutoff pushed back into the future re-opens a released block:
		# its unpicked rooms are held again until the new date
		from kamra.group_blocks import effective_cutoff
		if gb.get("released_on") and effective_cutoff(
				gb.cutoff_date, gb.check_in_date) >= getdate(nowdate()):
			gb.released_on = None
			frappe.db.set_value("Group Booking", gb.name, "released_on", None,
			                    update_modified=False)
	if status:
		gb.status = status
	gb.save(ignore_permissions=True)
	frappe.db.commit()  # nosemgrep: frappe-manual-commit -- persists the completed operation before returning to an external/public caller; reviewed as intentional
	return {"ok": True, "blocks": len(gb.blocks)}


@frappe.whitelist(methods=["POST"])
@require_perm("Group Booking", "book_group")
@retry_lost_race(turn=property_of("Group Booking", "group_booking"), refusal=NOTHING_BOOKED)
def pickup_group_room(group_booking: str, room_type: str, guest_name: str,
                      phone: str | None = None, adults: int = 2,
                      children: int = 0, idempotency_key: str | None = None):
	"""Name a guest into the block: creates a reservation on the group's
	dates against its held inventory. Every call books a room (a block is
	several identical rooms for one party); pass idempotency_key to make a
	retry safe."""
	gb = frappe.get_doc("Group Booking", group_booking)
	out = create_booking(
		property=gb.property, room_type=room_type,
		check_in_date=str(gb.check_in_date),
		check_out_date=str(gb.check_out_date),
		guest_name=guest_name, phone=phone,
		adults=int(adults), children=int(children),
		booking_type="Group", company=gb.company,
		group_booking=gb.name, source="Manual",
		idempotency_key=idempotency_key)
	if not out.get("idempotent_replay"):
		from kamra.savings import log_action
		log_action("group_pickup", "Group Booking", gb.name, gb.property,
		           rationale=f"{guest_name} picked up a {room_type.split('-')[-1]}"
		                     f" from block {gb.group_name}",
		           channel=agent_channel() or "Desk")
	return out


@frappe.whitelist(methods=["POST"])
@require_perm("Venue Booking", "manage_functions")
@retry_lost_race(turn=asked_property)
def create_group_block(property: str, group_name: str, check_in_date: str,
                       check_out_date: str, blocks,
                       company: str | None = None,
                       cutoff_date: str | None = None,
                       venue: str | None = None,
                       event_type: str | None = None,
                       event_date: str | None = None,
                       attendees: int = 0,
                       customer_phone: str | None = None,
                       notes: str | None = None):
	"""One call drafts the whole piece of MICE business: the group, its room
	block, and (optionally) the banquet event - the agent wedge: an inquiry
	agent turns "30 rooms + a 200-pax wedding on Dec 12" into a proposal."""
	assert_stay_length(check_in_date, check_out_date)
	if isinstance(blocks, str):
		blocks = frappe.parse_json(blocks)
	if any(flt(b.get("block_rate")) > 0 for b in blocks or []) and not _can_set_rate():
		frappe.throw(_("Only a Revenue Manager or Hotel Admin can set a group rate."),
		             frappe.PermissionError)
	gb = frappe.get_doc({
		"doctype": "Group Booking",
		"property": property,
		"group_name": group_name,
		"company": company,
		"check_in_date": check_in_date,
		"check_out_date": check_out_date,
		"cutoff_date": cutoff_date,
		"status": "Open",
		"notes": notes,
	})
	from kamra.booking_refs import resolve_room_type
	for b in blocks or []:
		gb.append("blocks", {
			# agents name room types the way staff do ("Deluxe", "DLX")
			"room_type": resolve_room_type(property, b.get("room_type")),
			"rooms_blocked": int(b.get("rooms_blocked") or 0),
			"block_rate": float(b.get("block_rate") or 0),
		})
	gb.insert(ignore_permissions=True)
	event = None
	if venue:
		ev = frappe.get_doc({
			"doctype": "Venue Booking",
			"property": property,
			"venue": venue,
			"event_type": event_type or "Other",
			"status": "Enquiry",
			"event_date": event_date or check_in_date,
			"customer_name": group_name,
			"customer_phone": customer_phone,
			"company": company,
			"attendees": int(attendees or 0),
			"group_booking": gb.name,
		})
		ev.insert(ignore_permissions=True)
		gb.event = ev.name
		gb.save(ignore_permissions=True)
		event = ev.name
	frappe.db.commit()  # nosemgrep: frappe-manual-commit -- persists the completed operation before returning to an external/public caller; reviewed as intentional
	from kamra.savings import log_action
	log_action("group_block_drafted", "Group Booking", gb.name, property,
	           minutes_saved=15,
	           rationale=f"Drafted block '{group_name}' "
	                     f"({sum(int(b.get('rooms_blocked') or 0) for b in blocks or [])} rooms"
	                     f"{' + event' if event else ''})")
	return {"group_booking": gb.name, "event": event, "status": gb.status}



@frappe.whitelist(methods=["POST"])
@require_perm("Property", "use_settings")
def my_connector_credentials(property: str):
	"""Personal MCP credentials for connecting Claude (or any MCP client)
	AS YOURSELF. The key acts with exactly your roles - Frappe enforces the
	same gates as the UI, so a front-desk connection can do front-desk
	things and nothing more. Regenerating invalidates the old secret.

	Platform-wide / service keys stay on the Developers page (IT admin)."""
	user = frappe.session.user
	api_key = frappe.db.get_value("User", user, "api_key")
	if not api_key:
		api_key = frappe.generate_hash(length=15)
	api_secret = frappe.generate_hash(length=15)
	u = frappe.get_doc("User", user)
	u.api_key = api_key
	u.api_secret = api_secret
	u.save(ignore_permissions=True)
	frappe.db.commit()  # nosemgrep: frappe-manual-commit -- persists the completed operation before returning to an external/public caller; reviewed as intentional
	from kamra.savings import log_action
	log_action("connector_key_issued", "User", user,
	           rationale="Personal MCP connector credentials (re)generated")
	return {"api_key": api_key, "api_secret": api_secret,
	        "base_url": frappe.utils.get_url(), "property": property,
	        "user": user}


@frappe.whitelist()
@require_perm("Folio", "view_folio")
def linked_records(doctype: str, name: str):
	"""The connective tissue: for any record, everything it's attached to -
	guest, reservation(s), folio(s), company, group, event - so every screen
	can offer one-tap paths to billing and editing. One endpoint, all types."""
	from kamra.authz import assert_guest_access, assert_record_access
	if doctype == "Guest":  # chain-wide: no property field to check
		assert_guest_access(name)
	elif frappe.db.exists("DocType", doctype):
		assert_record_access(doctype, name)
	out = {"guest": None, "guest_name": None, "reservations": [],
	       "folios": [], "company": None, "group_booking": None,
	       "group_name": None, "event": None, "event_type": None}

	def folios_for(filters):
		return frappe.get_all("Folio", filters=filters,
			fields=["name", "folio_type", "status", "balance",
			        "invoice_number"], order_by="creation asc")

	if doctype == "Reservation":
		r = frappe.db.get_value("Reservation", name,
			["guest", "guest_name", "company", "group_booking"], as_dict=True)
		if not r:
			frappe.throw(_("Reservation not found."))
		out.update(guest=r.guest, guest_name=r.guest_name, company=r.company,
		           group_booking=r.group_booking)
		out["folios"] = folios_for({"reservation": name})
	elif doctype == "Venue Booking":
		v = frappe.db.get_value("Venue Booking", name,
			["company", "group_booking", "customer_name", "event_type"],
			as_dict=True)
		if not v:
			frappe.throw(_("Event not found."))
		out.update(company=v.company, group_booking=v.group_booking,
		           guest_name=v.customer_name, event=name,
		           event_type=v.event_type)
		if v.group_booking:
			out["folios"] = folios_for(
				{"group_booking": v.group_booking, "folio_type": "Group"})
	elif doctype == "Group Booking":
		g = frappe.db.get_value("Group Booking", name,
			["company", "event", "group_name"], as_dict=True)
		if not g:
			frappe.throw(_("Group not found."))
		out.update(company=g.company, event=g.event, group_booking=name,
		           group_name=g.group_name)
		if g.event:
			out["event_type"] = frappe.db.get_value(
				"Venue Booking", g.event, "event_type")
		out["folios"] = folios_for(
			{"group_booking": name, "folio_type": "Group"})
	elif doctype == "Guest":
		out["guest"] = name
		out["guest_name"] = frappe.db.get_value("Guest", name, "full_name")
		filters = {"guest": name}
		scope = _property_scope()
		if scope:  # a restricted user sees only the stays at their properties
			filters["property"] = scope
		out["reservations"] = frappe.get_all("Reservation",
			filters=filters,
			fields=["name", "status", "check_in_date"],
			order_by="check_in_date desc", limit=5)
		out["folios"] = folios_for(filters)[-5:]
	if out["group_booking"] and not out.get("group_name"):
		out["group_name"] = frappe.db.get_value(
			"Group Booking", out["group_booking"], "group_name")
	return out


@frappe.whitelist()
@require_perm("Property", "view_locale")
def property_locale(property: str):
	"""Currency, number locale and tax vocabulary for this property, from its
	localization pack. Drives the frontend's money formatting and tax dropdowns
	so no screen hardcodes ₹ or GST %. `integrations` says which country
	integrations (gateways, tax return, ID checks) this property has."""
	from kamra.localization import (
		company_fields, desk_pages, desk_panel, front_desk_vocabulary, integrations, pack_for,
	)
	from kamra.settings import get_setting
	prop = frappe.get_cached_doc("Property", property)
	pack = pack_for(property)
	from kamra.assistant import assistant_status
	return {**pack.locale(prop), **front_desk_vocabulary(pack),
	        "integrations": integrations(pack),
	        # the pack's own pages the desk opens from the menu
	        "desk_pages": desk_pages(pack, property),
	        # the pack's desk menu by user profile (None: Kamra's own menu)
	        "desk_panel": desk_panel(pack),
	        "company_fields": company_fields(pack, property),
	        # no AI key: Kamra Agent asks for one at the end, so the menu leaves it out
	        "ai_assistant": assistant_status(property)["enabled"],
	        # the rate the server puts on any food & beverage charge, whatever
	        # rate the caller picked (_resolve_charge_gst) - so the folio's
	        # charge form shows the rate that will apply instead of a choice
	        # that is ignored
	        "fnb_tax_rate": float(pack.fnb_tax_rate(property)),
	        "fnb_charge_words": list(_FNB_WORDS),
	        # a dry property hides every alcohol field and label
	        "sells_alcohol": bool(int(get_setting(property, "sells_alcohol") or 0))}


@frappe.whitelist(methods=["POST"])
@require_perm("Property", "verify_tax_id")
def verify_tax_id(property: str, tax_id: str, business_name: str = ""):
	"""Check a buyer's tax ID before the invoice goes out, where the
	property's country pack offers it."""
	from kamra import localization as loc
	return loc.verify_tax_id(loc.pack_for(property), property, tax_id,
	                         business_name)


@frappe.whitelist(methods=["POST"])
@require_perm("Guest", "verify_id", scope={"guest": "Guest"})
def verify_guest_id(property: str, guest: str, id_type: str, consent: int = 0):
	"""Read the guest's ID document on file into the profile, where the
	property's country pack offers it. consent: the desk confirms the guest
	was told."""
	from kamra import localization as loc
	return loc.verify_guest_id(loc.pack_for(property), property, guest,
	                           id_type, consent)


@frappe.whitelist()
@require_perm("Night Audit Run", "e_invoicing")
def zatca_settings(property: str):
	"""The property's ZATCA (Saudi e-invoicing) settings, created from the
	property on first use, plus what is still missing for a valid invoice
	and where the invoice chain stands."""
	from kamra import zatca
	from kamra.crs import assert_property_access
	assert_property_access(property)
	s = zatca.settings_for(property)
	return {
		"name": s.name,
		"missing": zatca.readiness(s),
		"issued": frappe.db.count(zatca.RECORD, {"property": property}),
		"last_icv": s.last_icv,
		"onboarding_status": s.onboarding_status,
		"environment": s.environment,
	}


@frappe.whitelist()
@require_perm("Night Audit Run", "e_invoicing")
def zatca_invoice_xml(invoice_number: str, property: str,
                      document_type: str = "Invoice"):
	"""The UBL XML behind an issued invoice or credit note - for the
	accountant, an auditor or a ZATCA query."""
	from kamra.crs import assert_property_access
	assert_property_access(property)
	rec = frappe.db.get_value(
		"ZATCA Invoice", {"property": property, "invoice_number": invoice_number,
		                  "document_type": document_type},
		["xml", "uuid", "icv", "invoice_hash", "status"], as_dict=True)
	if not rec:
		frappe.throw(_("No ZATCA record for {0}.").format(invoice_number))
	return rec


@frappe.whitelist()
def localization_countries():
	"""Countries with a dedicated tax & invoicing pack, with the currency,
	time zone and tax vocabulary picking one sets up. Read-only reference
	data for the setup wizard and Settings."""
	from kamra.localization import supported_countries
	return supported_countries()


@frappe.whitelist()
@require_perm("Security Deposit", "view_refunds")
def pending_deposit_refunds(property: str):
	"""Returns a list of checked-out reservations with pending security deposit refunds
	for NEFT processing (e.g. Tuesday/Saturday payout batches).
	"""
	reservations = frappe.get_all(
		"Reservation",
		filters={"property": property, "status": "Checked Out"},
		fields=["name", "guest_name", "check_in_date", "check_out_date"]
	)

	pending = []
	for res in reservations:
		folio_name = frappe.db.get_value("Folio", {"reservation": res.name}, "name")
		if not folio_name:
			continue

		payments = frappe.get_all(
			"Folio Payment",
			filters={"parent": folio_name, "parenttype": "Folio"},
			fields=["payment_kind", "amount"]
		)

		deposits_sum = sum(p.amount for p in payments if p.payment_kind == "Security Deposit")
		refunds_sum = sum(p.amount for p in payments if p.payment_kind == "Refund")

		if deposits_sum > refunds_sum:
			pending.append({
				"reservation": res.name,
				"guest_name": res.guest_name,
				"check_out_date": res.check_out_date,
				"deposit_amount": float(deposits_sum),
				"refunded_amount": float(refunds_sum),
				"pending_refund": float(deposits_sum - refunds_sum)
			})

	return pending


# --- a payment link, emailed to the guest ------------------------------------
# The desk's "Email it", next to "Copy message" and "WhatsApp", wherever a
# payment link is created (the booking's deposit panel and the folio). The
# server reads the link from its record - never a URL or an amount sent by
# the browser - and mails the guest on the booking. A site may dress the
# email in its own brand: email_payment_link is the whitelisted method to
# override (override_whitelisted_methods), payment_link_to_email the check
# it reuses.

_LINK_MAIL_INACTIVE = ("Cancelled", "No Show")


def _payment_link_booking(reservation: str | None, folio: str | None):
	"""The booking the desk is looking at: named directly, or through one of
	its folios. A folio of no booking (a house or group account) has no guest
	to email."""
	if folio:
		of = frappe.db.get_value("Folio", folio, "reservation")
		if not of:
			frappe.throw(_("This folio is not a booking's: there is no guest to email."))
		if reservation and reservation != of:
			frappe.throw(_("This payment link is not this booking's."))
		reservation = of
	if not reservation:
		frappe.throw(_("Name the booking or the folio of the payment link."))
	res = frappe.get_doc("Reservation", reservation)
	assert_property_access(res.property)
	return res


def _booking_guest_email(res) -> str:
	from kamra.guest_email import of_booking
	return of_booking(res)


@frappe.whitelist()
@require_perm("Folio", "bill")
def payment_link_recipient(reservation: str | None = None, folio: str | None = None):
	"""Where "Email it" sends a payment link of this booking (or folio): the
	email of the booking's guest, or None - the button then says why not."""
	return {"email": _booking_guest_email(_payment_link_booking(reservation, folio)) or None}


def payment_link_to_email(link_id: str, reservation: str | None = None, folio: str | None = None) -> dict:
	"""The payment link `link_id` as its record holds it, once checked that it
	can be emailed: it is the current link of a folio of this booking (of
	`folio`, if named), the folio is open, the booking is not cancelled, the
	link has not been paid, and the guest has an email. Raises with the reason
	otherwise. {link_id, url, amount, currency, folio, reservation (the doc),
	email}."""
	res = _payment_link_booking(reservation, folio)
	link_id = str(link_id or "").strip()
	row = frappe.db.get_value(
		"Folio", {"reservation": res.name, "payment_link_id": link_id},
		["name", "status", "payment_link_url", "payment_link_amount"], as_dict=True) if link_id else None
	if not row or (folio and row.name != folio):
		# a newer link replaced it on the folio, or it is another booking's
		frappe.throw(_("This payment link is not this booking's current link: create a new one."))
	if row.status == "Closed":
		frappe.throw(_("The folio is closed: this payment link can no longer be paid."))
	if res.status in _LINK_MAIL_INACTIVE:
		frappe.throw(_("This booking is cancelled or a no-show: its payment link is not sent."))
	# a link paid in test mode (simulate_payment_link), or by a gateway that
	# names the payment after its link, posts a row with the link's id
	if frappe.db.exists("Folio Payment", {"parenttype": "Folio", "parent": row.name,
	                                      "reference": link_id, "payment_kind": ("!=", "Refund")}):
		frappe.throw(_("This payment link has already been paid."))
	url = (row.payment_link_url or "").strip()
	if not url.startswith(("https://", "http://")):
		frappe.throw(_("This payment link has no address to send."))
	email = _booking_guest_email(res)
	if not email:
		frappe.throw(_("The guest has no email address: add one to send the link by email."))
	from kamra import localization as loc
	currency = frappe.get_cached_value("Property", res.property, "currency") \
		or loc.default_currency(loc.pack_for(res.property))
	return {"link_id": link_id, "url": url, "amount": flt(row.payment_link_amount),
	        "currency": (currency or "").upper(), "folio": row.name, "reservation": res,
	        "email": email}


def log_payment_link_email(link: dict) -> None:
	"""The emailed link in the savings ledger, next to its "send_payment_link"
	(no address: the ledger is read by more people than the folio)."""
	from kamra.savings import log_action
	log_action("email_payment_link", "Folio", link["folio"], link["reservation"].property,
	           minutes_saved=2, rationale=f"Payment link {link['link_id']} emailed to the guest of "
	                                      f"{link['reservation'].name}")


@frappe.whitelist(methods=["POST"])
@require_perm("Folio", "bill")
def email_payment_link(link_id: str, reservation: str | None = None, folio: str | None = None):
	"""Email the guest of the booking its payment link `link_id`: one email,
	queued, with the link and its amount as the folio's record holds them
	(payment_link_to_email). The same permission as creating the link."""
	from frappe.utils import escape_html
	from kamra.payments import link_sent
	link = payment_link_to_email(link_id, reservation, folio)
	link_sent(link_id)
	res = link["reservation"]
	prop = frappe.get_cached_value("Property", res.property, "property_name") or res.property
	amount = f"{link['currency']} {link['amount']:,.2f}"
	url = escape_html(link["url"])
	frappe.sendmail(
		recipients=[link["email"]],
		subject=f"Payment for your booking {res.name} at {prop}",
		message=(f"<p>Hello {escape_html(res.guest_name or '')},</p>"
		         f"<p>Please pay <strong>{amount}</strong> for your booking {escape_html(res.name)} at "
		         f"{escape_html(prop)} ({res.check_in_date} → {res.check_out_date}).</p>"
		         f'<p><a href="{url}">Pay {amount}</a></p><p>{url}</p>'),
		reference_doctype="Reservation", reference_name=res.name)
	log_payment_link_email(link)
	return {"sent_to": link["email"], "link_id": link["link_id"]}


# --- a booking's details, emailed to the guest ---------------------------------
# The drawer's "Send booking details": one email to the guest on the booking
# with its state, dates and money as the drawer shows them now (_stay_balance
# and channel_payments.collection, the figures of Today and check-out too).
# A site may dress it in its own brand: email_booking_summary is the
# whitelisted method to override, booking_summary_to_email the check it reuses.

SUMMARY_STATUSES = ("Pending Payment", "Confirmed", "Checked In", "Checked Out", "Cancelled", "No Show")


def _booking_summary_booking(reservation: str | None):
	if not reservation:
		frappe.throw(_("Name the booking."))
	res = frappe.get_doc("Reservation", reservation)
	assert_property_access(res.property)
	return res


def _booking_summary_blocked(res) -> str | None:
	"""Why this booking's details cannot be emailed now, or None. A booking
	made directly whose only address is a platform's relay has none
	(guest_email.of_booking)."""
	if res.status not in SUMMARY_STATUSES:
		return "This booking is not made yet: its details can be sent once it is."
	if not _booking_guest_email(res):
		return "The guest has no email address: add one to send the booking's details."
	return None


@frappe.whitelist()
@require_perm("Folio", "bill")
def booking_summary_recipient(reservation: str) -> dict:
	"""Where "Send booking details" goes: {"email", "reason"} - the guest's
	email, or None and why the button is off."""
	res = _booking_summary_booking(reservation)
	reason = _booking_summary_blocked(res)
	return {"email": None if reason else _booking_guest_email(res), "reason": reason}


def booking_summary_to_email(reservation: str) -> dict:
	"""The booking `reservation` and its money as the drawer shows them, once
	checked that its details can be emailed. Raises with the reason otherwise,
	and while its bill cannot be worked out (`unknown`: a row another writer
	holds), so no figure that misses the nights to come is ever sent.
	{reservation (the doc), email, money (_stay_balance), collection}."""
	from kamra.channel_payments import collection
	res = _booking_summary_booking(reservation)
	if reason := _booking_summary_blocked(res):
		frappe.throw(reason)
	from kamra.channel_payments import paid_outside_shown
	money = _stay_balance(res.name)
	if money.get("unknown"):
		frappe.throw(_("The bill of this booking is being updated: try again in a minute."))
	return {"reservation": res, "email": _booking_guest_email(res),
	        "money": paid_outside_shown({res.name: money})[res.name], "collection": collection(res, money)}


def log_booking_summary_email(res) -> None:
	"""The emailed details in the savings ledger (no address)."""
	from kamra.savings import log_action
	log_action("email_booking_summary", "Reservation", res.name, res.property, minutes_saved=2,
	           rationale=f"Booking details of {res.name} emailed to the guest")


def _booking_summary_amounts(res, money: dict, col: dict | None) -> list:
	"""(label, amount) of the neutral email: a stay a group's bill pays has
	none; one the platform collected, only what is owed at the hotel."""
	from kamra.channel_payments import HOTEL, PAID_TO_PLATFORM, PLATFORM
	if money.get("source") == "group":
		return []
	rows = []
	if res.get("ota_collect") in PAID_TO_PLATFORM:
		owed = flt(money.get("due")) if res.ota_collect == PLATFORM else (
			flt(col["due"]) if col and (col["state"] == "refund_due" or (
				col["collector"] == HOTEL and col["state"] == "to_collect")) else 0.0)
		rows.append(("Due at the hotel", owed))
	else:
		rows += [("Total", flt(money.get("total"))), ("Paid", flt(money.get("paid"))), ("Due", flt(money.get("due")))]
	if col and col["state"] == "refund_due":
		rows.append(("In your favour", flt(col["guest_refund"])))
	return [(label, amount) for label, amount in rows if amount > 0.005]


@frappe.whitelist(methods=["POST"])
@require_perm("Folio", "bill")
@rate_limit(key="reservation", limit=5, seconds=3600)
def email_booking_summary(reservation: str) -> dict:
	"""Email the guest of the booking its details: state, dates and money
	(booking_summary_to_email). Never a payment link, nor one to change the
	booking. The same permission as a payment link."""
	from frappe.utils import escape_html
	from kamra import localization as loc
	data = booking_summary_to_email(reservation)
	res = data["reservation"]
	prop = frappe.get_cached_value("Property", res.property, "property_name") or res.property
	currency = (frappe.get_cached_value("Property", res.property, "currency")
	            or loc.default_currency(loc.pack_for(res.property)) or "").upper()
	rows = [("Booking", res.name), ("Status", res.status), ("Check-in", str(res.check_in_date)),
	        ("Check-out", str(res.check_out_date))]
	rows += [(label, f"{currency} {amount:,.2f}")
	         for label, amount in _booking_summary_amounts(res, data["money"], data["collection"])]
	frappe.sendmail(
		recipients=[data["email"]],
		subject=f"Your booking {res.name} at {prop}",
		message=(f"<p>Hello {escape_html(res.guest_name or '')},</p>"
		         f"<p>These are the details of your booking at {escape_html(prop)}.</p>"
		         + "".join(f"<p>{escape_html(label)}: {escape_html(value)}</p>" for label, value in rows)),
		reference_doctype="Reservation", reference_name=res.name)
	log_booking_summary_email(res)
	return {"sent_to": data["email"]}
