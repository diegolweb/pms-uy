"""Guest-facing booking engine API - the only allow_guest surface.

Read: property showcase + live availability with real quotes.
Write: one endpoint, create a Website booking. Everything else stays
behind auth. Money still comes only from the pricing engine.
"""

import re

import frappe
from frappe.rate_limiter import rate_limit
from frappe.utils import cint, date_diff

from kamra.authz import act_as
from kamra.booking_slugs import resolve_public_slug, slugify
from kamra.install import AGENT_EMAIL
from kamra.lost_race import LOST, NOTHING_BOOKED, no_way_back, retry_lost_race
from kamra.token_limit import rate_limit_token

# What one anonymous request may ask for, whatever the property sells: the work grows with each of them, and a booking
# does it holding the property's row. Far above any real stay.
MOST_NIGHTS = 400
MOST_AGES = 50
MOST_EXTRAS = 50


def _room_type_filters(property: str, listing_slug: str | None = None,
                       location_slug: str | None = None) -> dict:
	filters: dict = {"property": property, "disabled": 0}
	if listing_slug:
		filters["listing_slug"] = listing_slug
	if location_slug:
		filters["location_slug"] = location_slug
	return filters


def _room_type_payload(rt) -> dict:
	return {
		"name": rt.name,
		"room_type_name": rt.room_type_name,
		"listing_slug": rt.get("listing_slug"),
		"location_slug": rt.get("location_slug"),
		"description": rt.description,
		"base_price": float(rt.base_price),
		"base_occupancy": rt.base_occupancy,
		"adults_capacity": rt.adults_capacity,
		"children_capacity": rt.children_capacity,
		"max_total_occupants": int(rt.get("max_total_occupants") or 0),
		"bed_type": rt.bed_type,
		"room_view": rt.room_view,
		"room_category": rt.get("room_category"),
		"amenities": [a.strip() for a in re.split(r"[,\n]", rt.amenities or "") if a.strip()],
		"media": [
			{"media_type": m.media_type, "url": m.url, "caption": m.caption}
			for m in (rt.get("media") or [])
		],
		"location_name": rt.get("location_name"),
		"location_address": rt.get("location_address"),
		"google_maps_url": rt.get("google_maps_url"),
		"latitude": rt.get("latitude"),
		"longitude": rt.get("longitude"),
	}


def _property_payload(prop) -> dict:
	from kamra.localization import default_country

	return {
		"name": prop.name,
		"property_name": prop.property_name,
		"property_slug": prop.get("page_slug") or slugify(prop.property_name),
		"description": prop.get("showcase_description"),
		"permit_id": prop.get("permit_id"),
		"logo_url": prop.get("logo_url"),
		"hero_image": prop.get("hero_image"),
		"brand_accent": prop.get("brand_accent") or "Emerald",
		"star_category": prop.get("star_category"),
		"address_line": prop.address_line,
		"city": prop.city, "state": prop.state,
		"pincode": prop.pincode,
		"country": prop.get("country") or default_country(),
		"phone": prop.phone, "email": prop.email,
		"website": prop.website,
		"google_reviews_url": prop.get("google_reviews_url"),
		"tripadvisor_url": prop.get("tripadvisor_url"),
		"amenities": [a.strip() for a in re.split(r"[,\n]", prop.get("property_amenities") or "") if a.strip()],
		"checkin_time": str(prop.checkin_time or ""),
		"checkout_time": str(prop.checkout_time or ""),
		"privacy_contact": prop.get("privacy_contact") or prop.email or prop.phone,
		"guest_retention_months": prop.get("guest_retention_months") or 0,
		"driving_directions": prop.get("driving_directions"),
		"latitude": prop.get("latitude"),
		"longitude": prop.get("longitude"),
		"gallery": [
			{"url": m.url, "caption": m.caption}
			for m in (prop.get("gallery") or [])
		],
		"faqs": [
			{"question": f.question, "answer": f.answer}
			for f in (prop.get("faqs") or [])
		],
		"house_rules": prop.get("house_rules"),
		"pets_policy": prop.get("pets_policy"),
		"children_policy": prop.get("children_policy"),
		"extra_bed_policy": prop.get("extra_bed_policy"),
		"meta_title": prop.get("meta_title"),
		"meta_description": prop.get("meta_description"),
		"og_image": prop.get("og_image"),
		"page_slug": prop.get("page_slug"),
		"booking_engine_enabled": prop.get("booking_engine_enabled"),
		"payment_mode": prop.get("booking_payment_mode") or "Pay at hotel",
		"advance_percent": float(prop.get("advance_percent") or 0),
		"registration_fee": float(prop.get("registration_fee") or 0),
		"cleaning_fee": float(prop.get("cleaning_fee") or 0),
		"pets_allowed": int(prop.get("pets_allowed") or 0),
		"pet_charge": float(prop.get("pet_charge") or 0),
		"pet_charge_basis": prop.get("pet_charge_basis") or "Per stay",
		"security_deposit_amount": float(prop.get("security_deposit_amount") or 0),
		"minimum_nights": int(prop.get("minimum_nights") or 1),
		"maximum_nights": cint(prop.get("maximum_nights")),  # 0: no cap
		"free_cancel_days": int(prop.get("free_cancel_days") or 0),
		"cancellation_fee": prop.get("cancellation_fee") or "None",
		"has_cancellation_tiers": bool(prop.get("cancellation_tiers")),
		"booking_mode": prop.get("booking_mode") or "Instant",
		"property_kind": prop.get("property_kind") or "Hotel",
		"payment_gateway": _online_payment(prop.name),
	}


def _build_locations(prop, room_types: list[dict]) -> list[dict]:
	"""Group room types into shareable site/property cards for the catalog."""
	locations = []
	seen = {}
	for rt in room_types:
		key = rt["location_slug"] or rt["location_name"] or "__property__"
		if key not in seen:
			cover = None
			for m in rt.get("media") or []:
				if m.get("url"):
					cover = m["url"]
					break
			seen[key] = {
				"name": rt["location_name"] or prop.property_name,
				"slug": rt["location_slug"] or None,
				"address": rt["location_address"] or prop.address_line,
				"google_maps_url": rt["google_maps_url"],
				"latitude": rt["latitude"] if rt["location_name"] else prop.get("latitude"),
				"longitude": rt["longitude"] if rt["location_name"] else prop.get("longitude"),
				"phone": prop.get("phone"),
				"cover_image": cover or prop.get("hero_image"),
				"city": prop.city,
				"state": prop.state,
				"room_types": [],
				"listing_count": 0,
				"from_rate": rt["base_price"],
			}
			locations.append(seen[key])
		seen[key]["room_types"].append(rt["name"])
		seen[key]["listing_count"] = len(seen[key]["room_types"])
		seen[key]["from_rate"] = min(seen[key]["from_rate"], rt["base_price"])
		if not seen[key].get("cover_image"):
			for m in rt.get("media") or []:
				if m.get("url"):
					seen[key]["cover_image"] = m["url"]
					break
		# Prefer a maps pin from any listing that has one.
		if not seen[key].get("google_maps_url") and rt.get("google_maps_url"):
			seen[key]["google_maps_url"] = rt["google_maps_url"]
		if seen[key].get("latitude") is None and rt.get("latitude") is not None:
			seen[key]["latitude"] = rt["latitude"]
			seen[key]["longitude"] = rt["longitude"]
	return locations


@frappe.whitelist(allow_guest=True)
def catalog_index(property_slug: str | None = None):
	"""Entry point for /book — how many properties, sites, or listings to show.

	Several properties live: mode "properties" lists them, and the guest
	picks one - /book?property=<slug> (or /stay/<slug>) calls back with
	that property's slug and gets its own sites / listings / catalog."""
	from kamra.booking_slugs import property_for_slug

	if property_slug:
		chosen = property_for_slug(property_slug)
		if not chosen:
			frappe.throw(frappe._("Property not found."), frappe.DoesNotExistError)
		properties = [frappe._dict(name=chosen)]
	else:
		properties = frappe.get_all(
			"Property",
			filters={"booking_engine_enabled": 1, "disabled": 0},
			fields=["name", "property_name", "page_slug", "city", "state",
			        "hero_image", "logo_url", "property_kind",
			        "showcase_description"],
			order_by="property_name asc",
		)
	if len(properties) > 1:
		for p in properties:
			p["property_slug"] = p.get("page_slug") or slugify(p["property_name"])
			p["description"] = p.pop("showcase_description", None)
			# a card needs a "from" price and a photo even when the
			# property never set a hero image
			p["from_rate"] = float(frappe.db.sql(
				"""SELECT MIN(base_price) FROM `tabRoom Type`
				WHERE property = %s AND disabled = 0""", p.name)[0][0] or 0)
			if not p.get("hero_image"):
				cover = frappe.db.sql(
					"""SELECT m.url FROM `tabRoom Type Media` m
					JOIN `tabRoom Type` rt ON rt.name = m.parent
					WHERE m.parenttype = 'Room Type' AND rt.property = %s
					  AND rt.disabled = 0 AND IFNULL(m.url, '') != ''
					ORDER BY rt.base_price, m.idx LIMIT 1""", p.name)
				p["hero_image"] = cover[0][0] if cover else None
		return {"mode": "properties", "properties": properties,
		        "ui_locale": _public_locale(properties[0].name)}

	property_name = properties[0].name if properties else default_property()
	prop = frappe.get_doc("Property", property_name)
	room_types = []
	for rt_name in frappe.get_all(
		"Room Type", filters={"property": property_name, "disabled": 0},
		pluck="name", order_by="base_price asc",
	):
		room_types.append(_room_type_payload(frappe.get_doc("Room Type", rt_name)))
	locations = _build_locations(prop, room_types)
	sites = [loc for loc in locations if loc.get("slug")]

	if len(sites) > 1:
		return {
			"mode": "sites",
			"property": property_name,
			"sites": sites,
			"ui_locale": _public_locale(property_name),
		}
	if len(room_types) == 1 and room_types[0].get("listing_slug"):
		return {
			"mode": "single_listing",
			"property": property_name,
			"listing_slug": room_types[0]["listing_slug"],
		}
	return {
		"mode": "catalog",
		"property": property_name,
		"listing_count": len(room_types),
		"ui_locale": _public_locale(property_name),
	}


@frappe.whitelist(allow_guest=True)
def resolve_slug(slug: str):
	"""Resolve /stay/:slug to a listing or multi-listing site."""
	return resolve_public_slug(slug)


@frappe.whitelist(allow_guest=True)
def site_info():
	"""Public site metadata for the login/boot screen.

	demo_mode is true only on the seeded demo site (seed_demo sets the
	`kamra_demo_mode` default), so a real install never advertises the
	demo login accounts. The running version is for whoever signed in (the
	nav footer, a bug report): to anyone else it only says which known holes to
	try.
	"""
	from kamra import __version__
	signed_in = frappe.session.user != "Guest"
	return {
		"demo_mode": frappe.db.get_default("kamra_demo_mode") == "1",
		"app": "kamra",
		"version": __version__ if signed_in else None,
		# `bench --site <site> set-config kamra_channel nightly` labels a
		# channel build so it isn't mistaken for the last stable release;
		# kamra_build (a short commit id) is optional.
		"channel": (signed_in and frappe.conf.get("kamra_channel") or "")[:20] or None,
		"build": (signed_in and frappe.conf.get("kamra_build") or "")[:12] or None,
		**_brand(),
		# AGPL §13: the screens link to the corresponding source once the
		# deployment points them at its published copy with
		# `bench --site <site> set-config -p source_code_urls
		# '{"kamra": "<url>", "<app>": "<url>"}'`. Unset, no link (D-HR-25).
		"source_code": _source_code_links(frappe.conf.get("source_code_urls"),
			frappe.get_installed_apps()),
	}


def _source_code_links(conf_value, installed_apps: list[str]) -> list[dict[str, str]]:
	"""Where to get the source of each installed app, Kamra first.

	``conf_value`` is the site config ``source_code_urls`` ({app: url}).
	Anything that is not an object, any URL that is not http(s) and any app
	that is not installed is ignored: site_info is public and never raises.
	Without a usable URL of Kamra's own nothing is offered and no screen paints
	the link: it stays off until the deployment sets the key (D-HR-25)."""
	urls = conf_value if isinstance(conf_value, dict) else {}

	def usable(app):
		url = urls.get(app)
		if isinstance(url, str) and url.strip().lower().startswith(("https://", "http://")):
			return url.strip()
		return None

	if not usable("kamra"):
		return []
	links = [{"app": "kamra", "url": usable("kamra")}]
	links += [{"app": app, "url": usable(app)} for app in installed_apps
	          if app != "kamra" and usable(app)]
	return links


def _brand() -> dict:
	"""A hotel's or partner's own name and logo, shown next to Kamra's
	(co-branding, as ERPNext does). Read from Frappe's own Website and Navbar
	Settings; Frappe's stock app name "Frappe" counts as not set."""
	name = (frappe.get_website_settings("app_name") or "").strip()
	logo = (frappe.get_website_settings("app_logo")
	        or frappe.db.get_single_value("Navbar Settings", "app_logo"))
	return {"brand_name": None if name in ("", "Frappe") else name,
	        "brand_logo": logo or None}


@frappe.whitelist(allow_guest=True)
def default_property():
	"""Which Property the public booking engine (``/book``) should show.

	Each Kamra deploy is single-tenant: one site = one hotel/villa. The
	frontend used to hardcode the demo property name, which only worked
	on the seeded demo site and broke the booking engine on every other
	tenant (``Property <name> not found`` / permission error for Guest).

	Picks the Property with booking_engine_enabled=1; if none are flagged
	(fresh install) or several are, falls back to the first Property so
	the page still renders instead of hanging on a guest permission error.
	"""
	enabled = frappe.get_all(
		"Property", filters={"booking_engine_enabled": 1}, pluck="name", limit=1,
	)
	if enabled:
		return enabled[0]
	any_property = frappe.get_all("Property", pluck="name", limit=1)
	if any_property:
		return any_property[0]
	frappe.throw(frappe._("No property configured for this site."))
	raise  # frappe.throw always raises; CodeQL does not treat it as noreturn


def _public_locale(property: str) -> dict:
	"""How the public pages write the property's money. `tax_by_guest`: its
	country taxes what is charged to a stay by the guest (Uruguay: by their
	document), so an add-on's tax is only known at the hotel."""
	from kamra.languages import enabled_codes, public_booking_language
	from kamra.localization import asks_residence, pack_for, privacy_terms
	prop = frappe.get_cached_doc("Property", property)
	pack = pack_for(property)
	loc = pack.locale(prop)
	# "" is a valid symbol (generic pack shows bare numbers)
	return {"currency_symbol": loc.get("currency_symbol") or "",
	        "locale": loc.get("locale") or "en",
	        "currency": loc.get("currency") or "",
	        "default_language": public_booking_language(prop.get("booking_language")),
	        "enabled_languages": enabled_codes(),
	        "tax_by_guest": asks_residence(pack),
	        "tax_label": loc.get("tax_label") or "",
	        **privacy_terms(pack)}


def _public_property(prop):
	"""The property, if its public booking page is live (catalog_index's rule);
	every guest-facing read and write goes through this."""
	if not prop.get("booking_engine_enabled") or prop.get("disabled"):
		frappe.throw(frappe._("Online booking is not enabled for this property."))
	return prop


@frappe.whitelist(allow_guest=True)
def showcase(property: str, listing_slug: str | None = None,
             location_slug: str | None = None):
	"""Everything the public booking page needs to render."""
	prop = _public_property(frappe.get_doc("Property", property))

	room_types = []
	for rt_name in frappe.get_all(
		"Room Type",
		filters=_room_type_filters(property, listing_slug, location_slug),
		pluck="name", order_by="base_price asc",
	):
		room_types.append(_room_type_payload(frappe.get_doc("Room Type", rt_name)))

	locations = _build_locations(prop, room_types)

	experiences = frappe.get_all(
		"Experience",
		filters={"property": property, "disabled": 0,
		         "show_on_booking_page": 1},
		fields=["name", "experience_name", "category", "price", "duration",
		        "description", "image_url", "gst_rate"],
		order_by="category asc",
	)

	meal_plans = frappe.get_all(
		"Meal Plan", filters={"property": property, "disabled": 0},
		fields=["name", "code", "label", "price_per_adult"],
		order_by="price_per_adult asc",
	)

	return {
		"ui_locale": _public_locale(property),
		"property": _property_payload(prop),
		"room_types": room_types,
		"locations": locations,
		"meal_plans": meal_plans,
		"experiences": experiences,
		"scope": {
			"listing_slug": listing_slug,
			"location_slug": location_slug,
		},
	}


@frappe.whitelist(allow_guest=True)
def search_stay(property: str, check_in_date: str, check_out_date: str,
                adults: int = 2, children: int = 0,
                listing_slug: str | None = None,
                location_slug: str | None = None, pets: int = 0,
                child_ages=None, voucher_code: str | None = None,
                held_token: str = ""):
	"""Availability + real quoted price per room type for the stay.
	`rooms_left` counts each night on its own (kamra.siu.availability.stays_left).

	Each available row also carries `plans`: the stay quoted room only
	(first) and with each meal plan, so the page lists real totals per plan. A valid
	`voucher_code` discounts every quote, and each plan then keeps its
	undiscounted `list_amount` for the strike-through; an invalid one is
	ignored here (check_voucher tells the guest why).

	`child_ages` (e.g. [3, 8, 13]) lets each room type's age bands decide who
	is free, a child or an adult; without it `children` are all children.
	Each row says whether the room type can take the party: `available`, a
	`reason` when it cannot (and `minimum_nights` when the stay is too short),
	and `needs_confirmation` when the party is above what it sleeps but within
	the extra guests it allows by arrangement. Its quote's `late_cancel_days`:
	see sold_terms.late_cancel_days.

	`held_token`: the status token of the guest's own unpaid booking, which
	`book` would replace: the room it holds is not sold to anybody else."""
	from kamra import sold_terms
	from kamra.pricing import (
		NightWithoutPrice,
		capacity_overflow,
		quote,
		stay_restriction_error,
		stay_rules_refusal,
	)
	from kamra.siu.availability import stays_left

	nights = date_diff(check_out_date, check_in_date)
	if nights < 1:
		frappe.throw(frappe._("Check-out must be after check-in."))
	prop = _public_property(frappe.get_cached_doc("Property", property))
	_within_online_stay(prop, nights)
	ages = _child_ages(child_ages)
	_party(None, adults, children, None)  # at least one adult, before any work

	held = _unpaid_hold(held_token, property)
	mine = held.name if held else None
	frappe.flags.kamra_held_voucher = held.get("voucher") if held else None
	voucher = _usable_voucher(property, voucher_code, nights)
	# the first plan is the room-only price: a free plan (EP) when the
	# property has one, else no meal plan at all
	mps = frappe.get_all(
		"Meal Plan", filters={"property": property, "disabled": 0},
		fields=["name", "price_per_adult", "price_per_child"],
		order_by="price_per_adult asc")
	free = [m.name for m in mps if not (m.price_per_adult or m.price_per_child)]
	meal_plans = [free[0] if free else ""] + [m.name for m in mps if m.name not in free]
	policy, tiers = {f: prop.get(f) for f in sold_terms.POLICY_FIELDS}, sold_terms.tiers_of(property)
	results = []
	for rt in frappe.get_all(
		"Room Type",
		filters=_room_type_filters(property, listing_slug, location_slug),
		pluck="name", order_by="base_price asc",
	):
		left = stays_left(property, rt, check_in_date, check_out_date, exclude=mine)
		rtd = frappe.get_cached_doc("Room Type", rt)
		a, c, infants = _party(rtd, adults, children, ages)
		above, beds = capacity_overflow(rtd, a, c)
		row = {"room_type": rt, "rooms_left": left, "quote": None,
		       "available": bool(left), "adults": a, "children": c,
		       "infants": infants}
		if above > beds:
			row.update(available=False, reason=TOO_MANY_GUESTS)
			results.append(row)
			continue
		if above:
			row.update(needs_confirmation=True,
			           confirmation_reason=_over_capacity_note(above))
		blocked = left and stay_restriction_error(
			property, rt, None, check_in_date, check_out_date)
		if blocked:
			row.update(available=False, reason=blocked)
		elif left:
			try:
				plans = []
				for mp in meal_plans:
					pq = quote(property, rt, check_in_date, check_out_date,
					           a, c, mp or None, voucher_code=voucher,
					           pets=int(pets or 0), smaller_room_exclude=mine)
					plan = {"meal_plan": mp, "amount_after_tax": pq["amount_after_tax"],
					        **_payment_split(prop, pq["amount_after_tax"],
					                         pq.get("stay_rules"), nights)}
					if voucher:
						plan["list_amount"] = quote(
							property, rt, check_in_date, check_out_date, a, c,
							mp or None, pets=int(pets or 0),
							smaller_room_exclude=mine)["amount_after_tax"]
					if not plans:
						q = pq
					plans.append(plan)
				rules = q.get("stay_rules") or {}
				q.update(_payment_split(prop, q.get("amount_after_tax"), rules, nights))
				# said before paying: these dates are already past the free
				# cancellation days they are sold with
				q["late_cancel_days"] = sold_terms.late_cancel_days(
					sold_terms.build(policy, tiers, rules.get("non_refundable")), check_in_date)
				row["quote"] = q
				row["plans"] = plans
				# the stay rules of the dates (seasons and stay restrictions),
				# the same ones a channel manager is sent
				refused, need = stay_rules_refusal(prop, rules, check_in_date, check_out_date)
				if refused and need:
					row.update(available=False, minimum_nights=need, reason=refused)
				elif refused:
					row.update(available=False, reason=refused)
			except NightWithoutPrice:
				# a price set wrong: never offered, as a channel manager closes it
				frappe.clear_last_message()  # the desk's reason is not for the guest
				row.update(available=False, quote=None, plans=[], reason=frappe._(
					"These dates are closed to new bookings."))
			except Exception:
				pass  # still list the room type even if this date range cannot be quoted
		results.append(row)
	return results


def _within_online_stay(prop, nights: int) -> None:
	"""The property's `maximum_nights` caps what the public page quotes and
	books (longer stays go through the property); 0 or blank is no cap of its
	own, and then only MOST_NIGHTS does. Called before any work per night."""
	most = min(cint(prop.get("maximum_nights")) or MOST_NIGHTS, MOST_NIGHTS)
	if nights > most:
		frappe.throw(frappe._("Stays longer than {0} nights: please contact the hotel.").format(most))


def _usable_voucher(property: str, code: str | None, nights: int) -> str | None:
	"""The code when it is valid for this stay, else None."""
	if not (code or "").strip():
		return None
	from kamra.pricing import validate_voucher
	try:
		validate_voucher(property, code, nights)
	except frappe.ValidationError:
		return None
	return code.strip()


def _res_by_token(token: str):
	if not token or len(token) < 20:
		frappe.throw(frappe._("Invalid link."))
	name = frappe.db.get_value("Reservation", {"precheckin_token": token})
	if not name:
		frappe.throw(frappe._("This check-in link is not valid anymore."))
	return frappe.get_doc("Reservation", name)


def _guest_in_house(res) -> bool:
	"""Whether this booking's guest is staying now, on it or on another
	booking: the profile, and what it decides of the bill, is the same one."""
	return res.status == "Checked In" or bool(frappe.db.exists(
		"Reservation", {"guest": res.guest, "status": "Checked In"}))


@frappe.whitelist(allow_guest=True)
def precheckin_info(token: str):
	"""Stay summary for the pre-arrival check-in page."""
	res = _res_by_token(token)
	if res.status not in ("Confirmed", "Checked In"):
		frappe.throw(frappe._("This booking is no longer active."))
	prop = frappe.get_doc("Property", res.property)
	guest = frappe.get_doc("Guest", res.guest)
	from kamra.localization import front_desk_vocabulary, likely_nationality, pack_for
	vocab = front_desk_vocabulary(pack_for(res.property))
	return {
		"ui_locale": _public_locale(res.property),
		# which IDs this country accepts, and the likely nationality
		"id_types": vocab["id_types"],
		"id_type_hints": vocab["id_type_hints"],
		"default_nationality": likely_nationality(pack_for(res.property)),
		"property": {
			"property_name": prop.property_name,
			"logo_url": prop.get("logo_url"),
			"city": prop.city,
			"checkin_time": str(prop.checkin_time or ""),
			"phone": prop.phone,
			"house_rules": prop.get("house_rules"),
			"pets_policy": prop.get("pets_policy"),
			"children_policy": prop.get("children_policy"),
			"extra_bed_policy": prop.get("extra_bed_policy"),
			# drives what the guest is promised about their ID photo; the
			# page must not claim "deleted at checkout" under Store mode
			"id_retention": prop.get("id_retention") or "Store",
			"privacy_contact": prop.get("privacy_contact") or prop.get("email") or prop.phone,
			"guest_retention_months": prop.get("guest_retention_months") or 0,
		},
		"stay": {
			"reservation": res.name,
			"room_type": res.room_type.split("-")[-1],
			"check_in_date": str(res.check_in_date),
			"check_out_date": str(res.check_out_date),
			"nights": res.nights,
			"adults": res.adults,
			"children": res.children,
			"status": res.precheckin_status,
		},
		"guest": {
			"full_name": guest.full_name,
			"phone": guest.phone,
			"email": guest.email,
			"id_type": guest.id_type,
			# in house the desk has seen the ID: only the desk changes it
			"id_locked": _guest_in_house(res),
			"has_id_file": bool(guest.get("id_file")),
			"has_address_file": bool(guest.get("address_proof_file")),
			"nationality": guest.nationality,
			# a boolean, never a URL: Frappe refuses a Guest session any
			# private file, so the guest cannot see their own scan back and a
			# read-back endpoint would only be a brute-force oracle for the
			# token. "We have it" is all the page needs to say.
			"has_id_document": bool(res.get("id_document")),
			"id_document_on": str(res.get("id_document_on") or ""),
		},
		# the others staying, as named at booking: name and age only - their
		# ID details are never sent back to the link. A row the desk has
		# confirmed (an age or an ID) is locked: the guest cannot change it.
		"occupants": [{"row": o.name, "full_name": o.full_name,
		               "age": o.age or o.get("guest_stated_age") or None,
		               "has_id": bool(o.id_number or o.get("id_file")),
		               "locked": bool(o.age or o.id_number or o.get("id_file"))}
		              for o in res.get("occupants") or []],
	}


def _merge_precheckin_occupants(res, rows) -> None:
	"""The people staying with the guest, from the pre-check-in page. The
	list is the guest's own: a row left out is removed, and a row sent back
	is edited in place. Only rows the desk has not confirmed can change.

	An age from this page is only what the guest says: it goes in
	guest_stated_age, never in `age`, because `age` decides who stays free
	and the price must not move on an unverified word. The desk confirms it
	at check-in. A child's ID is not kept unless the register needs it."""
	from kamra.localization import (
		is_minor,
		likely_nationality,
		minor_id_kept,
		pack_for,
		validate_id_type,
	)
	if isinstance(rows, str):
		rows = frappe.parse_json(rows) if rows.strip() else []

	def locked(row) -> bool:
		return bool(row.age or row.id_number or row.get("id_file"))

	doc = frappe.get_doc("Reservation", res.name)
	pack = pack_for(doc.property)
	default_nat = likely_nationality(pack)
	by_row = {o.name: o for o in doc.get("occupants") or []}
	by_name = {(o.full_name or "").strip().lower(): o for o in doc.get("occupants") or []}
	kept = set()
	for o in (rows or [])[:20]:
		name = str(o.get("full_name") or "").strip()[:140]
		if not name or name.lower() == (doc.guest_name or "").strip().lower():
			continue
		# a blank or 0 age is not given (a baby's age is entered as 1)
		age = cint(o.get("age")) or None
		if age is not None and not 0 < age <= 120:
			age = None
		id_type = str(o.get("id_type") or "").strip()[:60]
		id_number = str(o.get("id_number") or "").strip()[:40]
		if is_minor(pack, age) and not minor_id_kept(pack, default_nat):
			id_type = id_number = ""
		if id_type and id_number:
			validate_id_type(doc.property, id_type)
		else:
			id_type = id_number = ""
		row = by_row.get(o.get("row")) or by_name.get(name.lower())
		if row is None:
			row = doc.append("occupants", {"full_name": name, "nationality": default_nat,
			                               "from_precheckin": 1})
			by_name[name.lower()] = row
		elif not locked(row):
			row.full_name = name
		kept.add(id(row))
		if not row.age and age is not None:
			row.guest_stated_age = age
		if id_number and not row.id_number:
			row.id_type, row.id_number = id_type, id_number
	for row in list(doc.get("occupants") or []):
		if id(row) not in kept and not locked(row):
			doc.remove(row)
	doc.save(ignore_permissions=True)


def _save_id_image(guest: str, data_url: str,
                   field: str = "id_file") -> str | None:
	"""Store a guest document (ID or address proof) as a PRIVATE file
	attached to their profile (upload or camera capture). Replaces any
	earlier copy in the same slot; deleted at checkout under
	Verify & Discard."""
	import base64
	import re as _re
	m = _re.match(r"^data:image/(jpeg|jpg|png|webp);base64,(.+)$",
	              data_url or "", _re.S)
	if not m:
		frappe.throw(frappe._("The ID photo must be a JPEG, PNG or WebP image."))
	if len(m.group(2)) > 8_000_000:  # ~6 MB decoded
		frappe.throw(frappe._("The ID photo is too large - please retake it."))
	content = base64.b64decode(m.group(2))
	# replace, never accumulate: one current ID document per guest
	for f in frappe.get_all("File", filters={
			"attached_to_doctype": "Guest", "attached_to_name": guest,
			"attached_to_field": field}, pluck="name"):
		frappe.delete_doc("File", f, force=True, ignore_permissions=True)
	ext = "jpg" if m.group(1) in ("jpeg", "jpg") else m.group(1)
	fdoc = frappe.get_doc({
		"doctype": "File",
		"file_name": f"{'address' if field == 'address_proof_file' else 'id'}-{guest}.{ext}",
		"attached_to_doctype": "Guest",
		"attached_to_name": guest,
		"attached_to_field": field,
		"is_private": 1,
		"content": content,
	}).insert(ignore_permissions=True)
	return fdoc.file_url


@frappe.whitelist(allow_guest=True, methods=["POST"])
@rate_limit(limit=60, seconds=3600)
@retry_lost_race(turn=lambda token, *a, **k: _res_by_token(token).property)
def precheckin_submit(token: str, id_type: str = "", id_number: str = "",
                      email: str = "", nationality: str = "",
                      address_line: str = "", city: str = "",
                      eta: str = "", special_requests: str = "",
                      signature: str = "", consent: int = 0,
                      id_image: str = "", address_image: str = "",
                      occupants: str = ""):
	"""Guest completes pre-arrival check-in and signs the registration card
	(PRD FR-20 - details + declaration + e-signature; the signed card becomes
	the paperless GRC the desk views at arrival). The guest can attach a
	photo of their ID - camera capture or upload - stored privately.

	Once the guest is in house the ID type, number and nationality are the
	desk's (the tax of the bill can go by them): the link refuses them and
	still takes the photo and the rest."""
	from kamra.id_documents import ACTIVE_STATUSES
	res = _res_by_token(token)
	if res.status not in ACTIVE_STATUSES:
		frappe.throw(frappe._("This booking is no longer active."))
	# the Guest profile is shared by all their stays: identity the desk
	# verified on any current stay stays locked, not only on this one
	if res.precheckin_status == "Verified" or frappe.db.exists("Reservation", {
			"guest": res.guest, "precheckin_status": "Verified",
			"status": ("in", ACTIVE_STATUSES)}):
		frappe.throw(frappe._("Check-in details were already verified by the desk."))
	in_house = _guest_in_house(res)
	if in_house and (id_type or id_number.strip() or nationality):
		frappe.throw(frappe._("You are already at the hotel: to change your ID details, ask at the desk."))
	if not in_house and (not id_type or not id_number.strip()):
		frappe.throw(frappe._("ID type and number are required."))
	if not in_house and id_type != frappe.db.get_value("Guest", res.guest, "id_type"):
		from kamra.localization import validate_id_type
		validate_id_type(res.property, id_type)

	# a signed card requires the declaration to be accepted
	signed = bool(signature and str(signature).startswith("data:image"))
	if signed and not int(consent or 0):
		frappe.throw(frappe._("Please accept the registration declaration to sign."))

	id_file = _save_id_image(res.guest, id_image) if id_image else None
	addr_file = (_save_id_image(res.guest, address_image,
	                            "address_proof_file")
	             if address_image else None)
	frappe.db.set_value("Guest", res.guest, {
		**({} if in_house else {
			"id_type": id_type,
			"id_number": id_number.strip(),
			"nationality": nationality or None,
		}),
		"email": email or None,
		"address_line": address_line or None,
		"city": city or None,
		**({"id_file": id_file} if id_file else {}),
		**({"address_proof_file": addr_file} if addr_file else {}),
	})
	frappe.db.set_value("Reservation", res.name, {
		"precheckin_status": "Submitted",
		"precheckin_on": frappe.utils.now_datetime(),
		"eta": eta or None,
		"special_requests": special_requests or res.special_requests,
		"precheckin_signature": signature if signed else None,
		"precheckin_consent": 1 if int(consent or 0) else 0,
	})
	if occupants:
		_merge_precheckin_occupants(res, occupants)
	if id_file:
		from kamra.localization import guest_document_changed
		guest_document_changed(guest=res.guest)

	from kamra.savings import log_action
	log_action(
		action_type="self_checkin",
		reference_doctype="Reservation",
		reference_name=res.name,
		property=res.property,
		minutes_saved=8,
		rationale="Guest completed pre-arrival check-in online",
		agent_name="Self Check-in",
		channel="API",
	)
	frappe.db.commit()  # nosemgrep: frappe-manual-commit -- persists the completed operation before returning to an external/public caller; reviewed as intentional
	return {"ok": True, "reservation": res.name}


@frappe.whitelist(allow_guest=True, methods=["POST"])
@rate_limit(limit=60, seconds=3600)
@rate_limit_token(10)
def precheckin_upload_id(token: str, data: str):
	"""The guest photographs their ID during pre-arrival check-in.

	Deliberately NOT Frappe's upload_file. That endpoint would need the
	site-wide `allow_guests_to_upload_files` setting, which opens
	unauthenticated upload to the whole site; on its guest branch it sets
	ignore_permissions and never sees a token, so it cannot tell whether this
	guest owns this booking; and it takes is_private from the client - i.e.
	it trusts the browser to protect an Aadhaar scan. Here the token is the
	gate, the rate limit is real, and privacy is not negotiable.

	Optional by design: nothing downstream requires a document. A guest with
	a cracked camera or a bad lobby connection must still be able to
	pre-register, so the submit gate never mentions this.
	"""
	from kamra.id_documents import store_id_document

	res = _res_by_token(token)
	if res.precheckin_status == "Verified":
		frappe.throw(frappe._("The desk has already verified your check-in details."))

	with act_as(GUEST_AGENT):
		# owning the File as the agent matters: File.has_permission short-
		# circuits True for doc.owner, so a human owner would hand that
		# person a way in that skips the booking's own permission check
		store_id_document(res, data, source="Guest")

	from kamra.savings import log_action
	log_action(
		action_type="id_document_upload",
		reference_doctype="Reservation",
		reference_name=res.name,
		property=res.property,
		minutes_saved=3,
		rationale="Guest uploaded their ID photo at self check-in",
		agent_name="Self Check-in",
		channel="API",
	)
	frappe.db.commit()  # nosemgrep: frappe-manual-commit -- persists the completed operation before returning to an external/public caller; reviewed as intentional
	return {"ok": True}


# The governed writer: guest-initiated actions are always written as this user
# so a guest can never post directly.
GUEST_AGENT = AGENT_EMAIL


@frappe.whitelist(allow_guest=True)
def laundry_info(token: str):
	"""Laundry price list + stay context for the in-stay guest page.
	Read-only — the guest sees what things cost, never a folio."""
	res = _res_by_token(token)
	if res.status != "Checked In":
		frappe.throw(frappe._("Laundry pickup is available once you're checked in."))
	guest = frappe.get_doc("Guest", res.guest)
	rates = frappe.get_all(
		"Laundry Rate",
		filters={"property": res.property, "disabled": 0},
		fields=["item_name", "service_type", "rate", "express_rate"],
		order_by="item_name asc, service_type asc",
	)
	from kamra.laundry import express_multiplier
	for r in rates:
		r["express_rate"] = r["express_rate"] or round(
			(r["rate"] or 0) * express_multiplier(res.property), 0)
	# is there already an open pickup for this room? (so the page can say so)
	pending = frappe.db.exists(
		"Laundry Order",
		{"room": res.room, "status": ["in", ["Requested", "Collected",
		                                     "In Process", "Ready"]]})
	return {
		"reservation": res.name,
		"room": res.room,
		"room_no": (res.room or "").split("-")[-1],
		"guest_name": guest.full_name,
		"property": res.property,
		"rates": rates,
		"has_open_order": bool(pending),
	}


@frappe.whitelist(allow_guest=True, methods=["POST"])
@rate_limit(limit=10, seconds=3600)
def request_guest_laundry(token: str, notes: str = "", express: int = 0):
	"""In-house guest asks housekeeping to pick their laundry up. Written on
	the guest's behalf by the governed agent — the guest never touches pricing
	or the folio; staff count and price the bag at the door (status
	'Requested', exactly where a staff-logged pickup lands)."""
	res = _res_by_token(token)
	if res.status != "Checked In":
		frappe.throw(frappe._("Laundry pickup is available once you're checked in."))
	# don't stack duplicate open requests for the same room
	existing = frappe.db.exists(
		"Laundry Order", {"room": res.room, "status": "Requested"})
	if existing:
		return {"ok": True, "order": existing, "already": True}

	with act_as(GUEST_AGENT):
		doc = frappe.get_doc({
			"doctype": "Laundry Order",
			"property": res.property,
			"room": res.room,
			"reservation": res.name,
			"status": "Requested",
			"express": 1 if int(express or 0) else 0,
			"notes": (notes or "").strip()[:200] or None,
		})
		doc.insert(ignore_permissions=True)

	from kamra.savings import log_action
	log_action(
		action_type="guest_laundry_request",
		reference_doctype="Laundry Order",
		reference_name=doc.name,
		property=res.property,
		rationale=f"Guest requested laundry pickup for {res.room}",
		agent_name="Guest Self-Service",
		channel="API",
	)
	frappe.db.commit()  # nosemgrep: frappe-manual-commit -- persists the completed operation before returning to an external/public caller; reviewed as intentional
	return {"ok": True, "order": doc.name}


TOO_MANY_GUESTS = "The property cannot accommodate the number of people requested."


class PriceChanged(frappe.ValidationError):
	"""The room is priced for another party than the search the guest booked
	from showed (HR-483: a smaller room was sold or freed meanwhile)."""


def _child_ages(child_ages) -> list[int] | None:
	"""Ages from the request - a list, a JSON list or "3,8,13". None when the
	caller sent only a children count."""
	if child_ages in (None, "", []):
		return None
	if isinstance(child_ages, str):
		raw = child_ages.strip()
		child_ages = frappe.parse_json(raw) if raw.startswith("[") else raw.split(",")
	if len(child_ages) > MOST_AGES:
		frappe.throw(TOO_MANY_GUESTS)
	ages = []
	for a in child_ages:
		if str(a).strip() == "":
			continue
		age = cint(a)
		if age < 0 or age > 17:
			frappe.throw(frappe._("Child ages must be between 0 and 17."))
		ages.append(age)
	return ages


def _extras(addons) -> list:
	"""The extras a booking asks for, a list or a JSON list."""
	if isinstance(addons, str):
		addons = frappe.parse_json(addons)
	if len(addons or []) > MOST_EXTRAS:
		frappe.throw(frappe._("This booking link is not valid."))
	return addons or []


def _party(rt_doc, adults, children, ages) -> tuple[int, int, int]:
	"""(adults, children, infants) for this room type: with ages, its own age
	bands decide; with only a count, every child is a child."""
	from kamra.pricing import party_by_age

	if cint(adults) < 1:
		frappe.throw(frappe._("At least one adult is required."))
	if cint(children) < 0:
		frappe.throw(frappe._("The number of children cannot be negative."))
	if ages is None:
		return cint(adults), cint(children), 0
	return party_by_age(rt_doc, cint(adults), ages)


def _over_capacity_note(above: int) -> str:
	return (f"{above} guest{'s' if above != 1 else ''} above what it sleeps: "
	        "possible only if the group is happy to share beds. The property "
	        "confirms the arrangement and the price for them.")


def _advance_terms(prop, total: float, rules: dict | None = None,
                   nights: int | None = None) -> tuple[float, str]:
	"""What the guest pays online now, and a human label - computed from the
	property's CURRENT booking-payment policy. Snapshotted onto the booking so
	a later policy change never re-bills an existing guest. A season marked
	full payment (holidays, December) takes the whole amount whatever the
	usual advance; a season with its own advance % (25, 50) asks that % for
	these dates. "First night" asks for one night: the stay's total (taxes
	and fees included) divided by its `nights`, the same for every night.
	`rules` is the quote's stay_rules."""
	rules = rules or {}
	mode = prop.get("booking_payment_mode") or "Pay at hotel"
	total = float(total or 0)
	sym = _public_locale(prop.name).get("currency_symbol", "") if prop.get("name") else ""
	season_pct = float(rules.get("advance_percent") or 0)
	if rules.get("full_payment") and mode != "Pay at hotel":
		return total, f"Full payment ({sym}{total:,.0f}) on booking for these dates"
	if mode == "Advance percent" or (season_pct and mode != "Pay at hotel"):
		pct = season_pct or float(prop.get("advance_percent") or 0)
		from kamra.pricing import advance_amount
		due = advance_amount(prop.get("name"), total, pct)
		return due, f"{pct:g}% advance ({sym}{due:,.0f}) now, rest at the hotel"
	if mode == "First night":
		from kamra.pricing import advance_amount
		due = min(total, advance_amount(prop.get("name"),
		                                total / max(cint(nights or 1), 1)))
		return due, f"One night ({sym}{due:,.0f}) now, rest at the hotel"
	if mode == "Registration fee":
		due = min(float(prop.get("registration_fee") or 0), total)
		return due, f"{sym}{due:,.0f} registration fee now, rest at the hotel"
	if mode == "Full online":
		return total, "Full amount paid online"
	return 0.0, "Pay at the hotel"


def _payment_split(prop, total: float, rules: dict | None = None,
                   nights: int | None = None) -> dict:
	"""Server-computed split the booking page shows: what is due now and
	what is left to pay at the hotel. The browser never derives these."""
	from kamra.pricing import advance_amount
	total = float(total or 0)
	due, policy = _advance_terms(prop, total, rules, nights)
	return {
		"advance_due": due,
		"balance_at_hotel": advance_amount(prop.get("name"), max(0.0, total - due)),
		"payment_policy": policy,
	}


# ── the deposit of a web booking, paid online ─────────────────────────────

# a link that can be paid needs a few minutes of life (gateways refuse one
# that ends sooner): a hold with an online deposit is never shorter than this
ONLINE_HOLD_MINUTES = 10
# bookings followed from a hold to the one in its place (_hold_in_place_of): a guest corrects a few times, not this many
MOST_REPLACED = 50


def _status_signature(reservation: str) -> str:
	import hashlib
	import hmac

	from frappe.utils.password import get_encryption_key

	return hmac.new(get_encryption_key().encode(),
	                f"kamra-booking-status:{reservation}".encode(),
	                hashlib.sha256).hexdigest()[:32]


def booking_status_token(reservation: str) -> str:
	"""A read-only key to one web booking's status: "<reservation>.<32 hex>",
	HMAC-SHA256 of "kamra-booking-status:<reservation>" with the site's
	encryption key. Not the pre-check-in token: this one travels inside the
	payment gateway's return address."""
	return f"{reservation}.{_status_signature(reservation)}"


def _res_by_status_token(token: str):
	import hmac

	name, _, signature = (token or "").strip().rpartition(".")
	if not (name and len(signature) == 32
	        and hmac.compare_digest(signature, _status_signature(name))
	        and frappe.db.exists("Reservation", name)):
		frappe.throw(frappe._("This booking link is not valid."), frappe.PermissionError)
	return frappe.get_doc("Reservation", name)


def _unpaid_hold(token: str | None, property: str):
	"""The web booking of a status token while it only holds a room, with
	nothing paid; None for anything else (a wrong token included: the caller
	goes on as if none was given)."""
	if not token:
		return None
	try:
		res = _res_by_status_token(token)
	except frappe.PermissionError:
		frappe.clear_last_message()
		return None
	if (res.property != property or res.source != "Website" or float(res.advance_paid or 0)
			or res.status not in ("Pending Payment", "Held")):
		return None
	return res


def _hold_in_place_of(token: str, property: str, key: str | None):
	"""The unpaid hold of a status token or, when a correction sent from another tab already took its place, that one.
	None too when the booking of `key` is already made: it is a retry, and that one is the answer."""
	from kamra.reservation_state import find_by_idempotency
	held = _unpaid_hold(token, property)
	if not token or held or find_by_idempotency(property, (key or "").strip()):
		return held
	followed = {token}
	while not held and len(followed) <= MOST_REPLACED:
		token = frappe.cache.get_value(f"kamra_replaced_hold:{token}", use_local_cache=False)
		if not token or token in followed:
			break
		followed.add(token)
		held = _unpaid_hold(token, property)
	return held


def _online_payment(property: str) -> str | None:
	"""The gateway that takes this property's web deposits, or None: its
	country pack offers one and an enabled Payment Gateway Settings names it."""
	from kamra import localization as loc

	offered = loc.payment_gateways(loc.pack_for(property))
	if not offered:
		return None
	gateway = frappe.db.get_value("Payment Gateway Settings",
	                              {"property": property, "enabled": 1}, "gateway")
	return gateway if gateway in offered else None


def _return_origins() -> set[str]:
	conf = frappe.conf.get("booking_return_origins") or []
	if isinstance(conf, str):
		conf = conf.split(",")
	return {o.strip().rstrip("/").lower() for o in conf if isinstance(o, str) and o.strip()}


def _return_url(return_url: str | None, token: str) -> str:
	"""Where the gateway sends the guest back: this site's /kamra/book, or a
	page of the caller's own on an origin listed in site config
	booking_return_origins (exact scheme://host[:port]); anything else ->
	frappe.ValidationError. Always with booking=<token> in its query."""
	from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

	from frappe.utils import get_url

	parts = urlsplit((return_url or "").strip() or get_url("/kamra/book"))
	own = urlsplit(get_url())
	allowed = {f"{own.scheme}://{own.netloc}".lower()} | _return_origins()
	if (parts.scheme not in ("http", "https") or not parts.hostname
	        or parts.username or parts.password
	        or f"{parts.scheme}://{parts.netloc}".lower() not in allowed):
		frappe.throw(frappe._("This return address is not allowed."))
	query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k != "booking"]
	return urlunsplit((parts.scheme, parts.netloc, parts.path or "/",
	                   urlencode([*query, ("booking", token)]), ""))


def _zoned(value) -> str | None:
	"""A stored datetime (the site's time zone, naive) as ISO 8601 with its
	offset, so the guest's browser can show it in the guest's own time."""
	if not value:
		return None
	from zoneinfo import ZoneInfo

	from frappe.utils import get_datetime, get_system_timezone

	return get_datetime(value).replace(
		microsecond=0, tzinfo=ZoneInfo(get_system_timezone())).isoformat()


def _hold_is_live(res) -> bool:
	from frappe.utils import get_datetime, now_datetime

	return bool(res.status == "Pending Payment" and res.hold_expires_on
	            and get_datetime(res.hold_expires_on) > now_datetime())


def _deposit_left(res) -> float:
	"""What is left of the advance the booking page asked for, never more than
	what is left to pay on the booking now."""
	from kamra.api import stay_due

	left = round(float(res.advance_due or 0) - float(res.advance_paid or 0), 2)
	if left <= 0:
		return left
	due = stay_due(res.name)
	return left if due is None else min(left, due)


def _guest_folio(reservation: str):
	return frappe.db.get_value(
		"Folio", {"reservation": reservation, "folio_type": "Guest"},
		["name", "status", "payment_link_url", "payment_link_amount"], as_dict=True)


@retry_lost_race(entry_only=False)
def _deposit_link(reservation: str, amount: float, return_url: str | None) -> str:
	"""Ask the property's gateway for a link to the booking's deposit, as the
	booking page's agent; the link goes back to the booking's status page and,
	where the gateway's provider offers one, is the hotel's own payment page.
	Call it with nothing left to save: a lost transaction starts over from here."""
	from kamra import payments

	with act_as(GUEST_AGENT):
		try:
			link = payments.booking_deposit_link(
				reservation, amount,
				return_url=_return_url(return_url, booking_status_token(reservation)),
				guest_page=True)
		except frappe.QueryDeadlockError:
			# nothing of it was saved, and the gateway no longer charges the link it gave (create_payment_link)
			frappe.flags.kamra_no_way_back = False
			raise
	return link["url"]


def _link_of_a_new_booking(reservation: str, amount: float, return_url: str | None) -> dict:
	"""The link to pay a booking just saved, for book's answer. The booking stays whatever happens here: a link that
	could not be made leaves it held, as without a gateway, and its page asks for another."""
	frappe.db.savepoint("kamra_web_deposit")
	try:
		url, failed = _deposit_link(reservation, amount, return_url), False
	except Exception as e:
		try:
			frappe.db.rollback(save_point="kamra_web_deposit")
		except Exception:
			frappe.db.rollback()  # the savepoint went with a lost transaction, and the booking is saved
		url, failed = None, True
		frappe.log_error(title="Web booking deposit link failed",
		                 message=type(e).__name__,
		                 reference_doctype="Reservation", reference_name=reservation)
	no_way_back()
	frappe.db.commit()  # nosemgrep: frappe-manual-commit -- persists the completed operation before returning to an external/public caller; reviewed as intentional
	return {"payment_url": url, "payment_error": failed}


_TAG = re.compile(r"[^A-Za-z0-9_.\-]+")


def clean_source_tag(property: str, tag: str | None) -> str | None:
	"""A booking link's tag as stored: letters, digits, _ . - only, at most
	60 characters; None when booking links are off at the property."""
	from kamra.settings import get_setting
	tag = _TAG.sub("-", (tag or "").strip()).strip("-")[:60]
	if not tag or not cint(get_setting(property, "booking_links")):
		return None
	return tag


def _note_wanted_details(res, guest_name: str, phone: str, email: str, people: int, special_requests: str) -> None:
	"""The guest went back to correct something and their booking stays as it
	is: what they typed instead, for the desk, in a comment and the bell. Once
	for the same correction. The comment goes with the guest's erasure."""
	from html import unescape

	from frappe import _

	from kamra.notifications import in_desk_language, record
	from kamra.phone import canonical, region_for
	from kamra.privacy import WANTED_DETAILS

	def plain(value) -> str:
		return " ".join(str(value or "").split())

	old = frappe.db.get_value("Guest", res.guest, ["full_name", "phone", "email"], as_dict=True) or frappe._dict()
	region = region_for(res.property)
	wanted = []
	if plain(email) and plain(email).lower() != plain(old.email).lower():
		wanted.append(plain(email)[:140])
	if canonical(phone, region) != canonical(old.phone, region):
		wanted.append(plain(phone)[:40])
	if plain(guest_name).casefold() != plain(old.full_name).casefold():
		wanted.append(plain(guest_name)[:140])

	def say() -> str:
		more = []
		if people != cint(res.adults) + cint(res.children):
			more.append(_("{0} guests").format(people))
		if plain(special_requests) and plain(special_requests) != plain(res.special_requests):
			more.append(plain(special_requests)[:500])
		if not wanted and not more:
			return ""
		return _("The guest wanted to correct their details with the payment under way, and they were not changed. "
		         "They typed: {0}").format(" · ".join(wanted + more))

	text = in_desk_language(res.property, say)
	mine = {"reference_doctype": "Reservation", "reference_name": res.name, "subject": WANTED_DETAILS}
	if not text or text in [unescape(c or "") for c in frappe.get_all("Comment", pluck="content", filters=mine)]:
		return
	frappe.get_doc({"doctype": "Comment", "comment_type": "Comment", **mine,
	                "content": frappe.utils.escape_html(text)}).insert(ignore_permissions=True)
	record(res.property, "front-desk", f"{res.name}: {text}", doctype="Reservation", name=res.name,
	       route=f"/reservations?open={res.name}")


def _kept_booking(res) -> dict:
	"""book's answer when the guest's own booking stays as it is."""
	live = _hold_is_live(res)
	return {
		"reservation": res.name,
		"amount_after_tax": float(res.amount_after_tax or 0),
		"advance_due": float(res.advance_due or 0),
		"pay_at_hotel": False,
		"status": res.status,
		"needs_confirmation": False,
		"idempotent_replay": 1,
		"status_token": booking_status_token(res.name),
		"payment_url": None,
		"payment_expires_on": _zoned(res.hold_expires_on) if live else None,
		"payment_gateway": _online_payment(res.property),
		"payment_error": False,
	}


@frappe.whitelist(allow_guest=True, methods=["POST"])
@rate_limit(limit=20, seconds=3600)
def book(property: str, room_type: str, check_in_date: str,
         check_out_date: str, guest_name: str, phone: str,
         email: str = "", adults: int = 2, children: int = 0,
         meal_plan: str = "", special_requests: str = "", addons=None,
         voucher_code: str = "", idempotency_key: str = "", pets: int = 0,
         child_ages=None, marketing_consent: int = 0, return_url: str = "", source_tag: str = "",
         replaces: str = "", seen_priced_guests=None):
	"""Create a Website booking. `source_tag` is the src / utm_source tag of
	the booking link the guest came in on, kept on the reservation when the
	property has booking links on (#560). An existing guest profile is reused when
	both the phone and the full name match; staff verify at check-in.
	The advance owed is computed from the property's
	current payment policy and snapshotted onto the booking.

	Instant mode (default): Confirmed when nothing is due now, else
	Pending Payment with a hold window. Request to Book: Requested (no
	inventory) until the host approves. A party above what the room sleeps,
	within the extra guests it allows, is also Requested: the host confirms
	the sleeping arrangement and agrees the price for them.

	When the property takes payments online (_online_payment), a held
	booking comes back with `payment_url`, the gateway's link for its
	deposit, valid while the hold lasts (`payment_expires_on`); the gateway
	sends the guest back to `return_url` (see _return_url) with the
	booking's `status_token`, which booking_status reads. A link the gateway
	fails to make leaves the booking held, with `payment_error`.

	`replaces`: the status token of the unpaid booking the guest went back
	from to correct something. It is released as this one is saved, so the
	guest never holds two rooms nor finds their own sold out. With a payment
	under way it is kept: the same stay answers with that booking, and another
	stay is booked besides it.

	`seen_priced_guests`: the quote's "priced_guests" of the search the guest
	booked from (HR-483). When the room would now be priced for another party -
	a smaller room sold or freed meanwhile -, nothing is booked: PriceChanged,
	and the page sends the guest back to the search.
	"""
	if not guest_name.strip() or not phone.strip():
		frappe.throw(frappe._("Name and phone are required."))
	_return_url(return_url, "")  # an unlisted origin is refused before anything is booked
	# and so is what is out of all proportion: from here on the booking waits for the property's row and holds it
	_within_online_stay(_public_property(frappe.get_cached_doc("Property", property)),
	                    date_diff(check_out_date, check_in_date))
	child_ages, addons = _child_ages(child_ages), _extras(addons)

	held, free = _ask_about_the_hold(replaces, property, idempotency_key)
	answer = _book(
		held, free, property, room_type, check_in_date, check_out_date, guest_name, phone, email=email,
		adults=adults, children=children, meal_plan=meal_plan, special_requests=special_requests, addons=addons,
		voucher_code=voucher_code, idempotency_key=idempotency_key, pets=pets, child_ages=child_ages,
		marketing_consent=marketing_consent, return_url=return_url, source_tag=source_tag,
		seen_priced_guests=seen_priced_guests)
	if answer.pop("wants_link", False):
		answer.update(_link_of_a_new_booking(answer["reservation"], answer["advance_due"], return_url))
	return answer


@retry_lost_race(entry_only=False, refusal=NOTHING_BOOKED)
def _ask_about_the_hold(replaces: str, property: str, key: str | None) -> tuple:
	"""(the unpaid hold the guest came back from or None, whether it can give way), with its links annulled and saved.
	Apart from the booking (_book), which can start over without asking the gateway again."""
	held = _hold_in_place_of(replaces, property, key)
	if not held:
		return None, False
	from kamra.reservation_state import may_replace_hold
	with act_as(GUEST_AGENT):
		try:
			free = may_replace_hold(held)
		except LOST:
			# all it asked the gateway was how the links stand and to annul them: asked again, the answer is the same
			frappe.flags.kamra_no_way_back = False
			raise
	frappe.db.commit()  # nosemgrep: frappe-manual-commit -- the gateway's links are already annulled; the booking starts a transaction of its own
	return held, free


@retry_lost_race(entry_only=False, refusal=NOTHING_BOOKED)  # it waits for the property's lock before it reads anything
def _book(held, free: bool, property: str, room_type: str, check_in_date: str, check_out_date: str,
          guest_name: str, phone: str, *, email, adults, children, meal_plan, special_requests, addons,
          voucher_code, idempotency_key, pets, child_ages, marketing_consent, return_url, source_tag,
          seen_priced_guests):
	"""book, once the hold it takes the place of was asked about. Until the booking is saved (no_way_back) nothing is
	asked of anybody outside, so a lost transaction starts over from here."""
	def same_stay(res) -> bool:
		return (res.room_type, str(res.check_in_date), str(res.check_out_date)) == (
			room_type, str(check_in_date), str(check_out_date))

	def keep(res) -> dict:
		res = frappe.get_doc("Reservation", res.name)
		with act_as(GUEST_AGENT):
			_note_wanted_details(res, guest_name, phone, email, cint(adults) + cint(children), special_requests)
		return _kept_booking(res)

	if held and not free:
		if same_stay(held):
			return keep(held)
		held = None
	# before the price is read: a booking made at the same moment waits here
	from kamra.kamra.doctype.reservation.reservation import lock_property_for_inventory
	lock_property_for_inventory(property)
	if held:
		other = _hold_in_place_of(booking_status_token(held.name), property, idempotency_key)
		if other and other.name != held.name:
			# saved from another tab while this one waited, and its link is being made: it is not released now
			if same_stay(other):
				return keep(other)
			frappe.throw(frappe._(NOTHING_BOOKED), title=frappe._("Try again"))
		# before the price too: the hold gives back its use of the voucher
		from kamra.reservation_state import replace_hold
		with act_as(GUEST_AGENT):
			replace_hold(held.name)

	from kamra.pricing import capacity_overflow

	prop = _public_property(frappe.get_cached_doc("Property", property))
	rtd = frappe.get_cached_doc("Room Type", room_type)
	adults, children, infants = _party(rtd, adults, children, child_ages)
	above, beds = capacity_overflow(rtd, adults, children)
	if above > beds:
		frappe.throw(TOO_MANY_GUESTS)

	# a guest may only add experiences the hotel actually publishes for this
	# property - never a private, disabled or another property's experience,
	# and always at the hotel's own price (qty is all the guest controls)
	public_ids = set(frappe.get_all(
		"Experience",
		filters={"property": property, "disabled": 0, "show_on_booking_page": 1},
		pluck="name",
	))
	safe_addons = [
		{"experience": a["experience"], "qty": max(1, int(a.get("qty") or 1))}
		for a in addons
		if a.get("experience") in public_ids
	]

	from kamra.api import create_booking
	from kamra.pricing import NightWithoutPrice, advance_amount
	from kamra.pricing import quote as price_quote
	from kamra.reservation_state import resolve_instant_status

	mode = getattr(prop, "booking_mode", None) or "Instant"
	hold_minutes = cint(getattr(prop, "hold_minutes", None) or 120)
	gateway = _online_payment(property)
	if gateway:
		hold_minutes = max(hold_minutes, ONLINE_HOLD_MINUTES)
	key = (idempotency_key or "").strip() or None

	# Peek at payment terms before insert so Instant can choose status.
	try:
		q = price_quote(
			property, room_type, check_in_date, check_out_date,
			int(adults), int(children), meal_plan or None,
			voucher_code=voucher_code or None, pets=int(pets or 0),
		)
	except NightWithoutPrice:
		frappe.clear_last_message()  # the desk's reason is not for the guest
		frappe.throw(frappe._("These dates are closed to new bookings."))
	# a retry with a key that already has its booking gets that booking back
	# (create_booking), whatever the rooms free now
	from kamra.reservation_state import find_by_idempotency
	replay = bool(key and find_by_idempotency(property, key))
	if (seen_priced_guests not in (None, "") and not replay
			and cint(seen_priced_guests) != q["priced_guests"]):
		frappe.throw(frappe._("The price of this room changed while you were booking. Go back to the search to see the current price."), exc=PriceChanged)
	stay_rules = q.get("stay_rules") or {}
	nights = date_diff(check_out_date, check_in_date)
	advance_due, policy = _advance_terms(
		prop, float(q["amount_after_tax"] or 0), stay_rules, nights)

	status = None
	hold_expires_on = None
	assign_room = 1
	if mode == "Request to Book" or above:
		status = "Requested"
		assign_room = 0
	else:
		status, hold_expires_on = resolve_instant_status(
			advance_due=advance_due, hold_minutes=hold_minutes,
		)

	with act_as(GUEST_AGENT):
		# the agent may see every guest profile, the anonymous caller may not:
		# a blacklisted number gets the hidden refusal (validate_blacklist)
		# Hotel Roosevelt (HR-426): a site app may name the profile this booking
		# goes under (kamra_public_booking_guest hook: property, guest_name,
		# phone, email -> a Guest or None); None leaves the choice to Kamra
		guest = None
		for hook in frappe.get_hooks("kamra_public_booking_guest") or []:
			guest = frappe.get_attr(hook)(property=property, guest_name=guest_name,
			                              phone=phone, email=email) or guest
		frappe.flags.kamra_public_booking = True
		started = frappe.utils.now_datetime()  # creation keeps microseconds
		try:
			result = create_booking(
				property=property,
				room_type=room_type,
				check_in_date=check_in_date,
				check_out_date=check_out_date,
				guest=guest,
				guest_name=guest_name,
				phone=phone,
				adults=adults,
				# infants are on the booking but free and take no bed
				children=children + infants,
				stay_details={"infants": infants} if infants else None,
				over_capacity_guests=above,
				over_capacity_reason=(
					f"Booked online for {above} above capacity - the property "
					"confirms the sleeping arrangement and price") if above else None,
				pets=int(pets or 0),
				meal_plan=meal_plan or None,
				voucher_code=voucher_code or None,
				source="Website",
				addons=safe_addons or None,
				assign_room=assign_room,
				status=status,
				idempotency_key=key,
				hold_expires_on=str(hold_expires_on) if hold_expires_on else None,
			)
		finally:
			frappe.flags.kamra_public_booking = False
		if seen_priced_guests not in (None, "") and not result.get("idempotent_replay"):
			# still inside the inventory lock, before anything is committed: a
			# party priced otherwise now undoes the booking (HR-483)
			from kamra.pricing import priced_party
			pa, pc = priced_party(property, rtd, adults, children, check_in_date, check_out_date)
			if pa + pc != cint(seen_priced_guests):
				frappe.throw(frappe._("The price of this room changed while you were booking. Go back to the search to see the current price."), exc=PriceChanged)
		# snapshot the advance owed from the policy in force RIGHT NOW, so a
		# later change to the property's payment config never re-bills this guest
		total = float(result["amount_after_tax"] or 0)
		# Recompute against the saved total (voucher / engine may differ).
		advance_due, policy = _advance_terms(prop, total, stay_rules, nights)
		updates = {
			"advance_due": advance_due,
			"payment_policy": policy,
			"is_pay_at_hotel": 1 if advance_due < total else 0,
		}
		if special_requests:
			updates["special_requests"] = special_requests
		tag = clean_source_tag(property, source_tag)
		if tag:
			updates["source_tag"] = tag
		# Instant + pay-at-hotel: if pre-insert peek overestimated advance,
		# promote Pending Payment → Confirmed.
		if (
			mode == "Instant"
			and not result.get("idempotent_replay")
			and result.get("status") == "Pending Payment"
			and advance_due <= 0
		):
			frappe.flags.kamra_status_transition = True
			try:
				updates["status"] = "Confirmed"
				updates["hold_expires_on"] = None
			finally:
				frappe.flags.kamra_status_transition = False
		frappe.db.set_value("Reservation", result["reservation"], updates)
		# a profile reused on phone + name is not proof of identity: never
		# replace its email or record consent on that person's behalf
		guest_email, created = frappe.db.get_value(
			"Guest", result["guest"], ["email", "creation"])
		new_guest = created >= started
		if email and (new_guest or not guest_email):
			frappe.db.set_value("Guest", result["guest"], "email", email)
		if cint(marketing_consent) and new_guest:
			# the guest ticked the (unticked by default) offers box
			from kamra.privacy import set_marketing_consent
			set_marketing_consent(result["guest"], 1, "Booking Page", property)
		no_way_back()
		# only towards a booking made just now, never back to one already there: the trail cannot come round
		if held and held.name != result["reservation"] and not result.get("idempotent_replay"):
			frappe.cache.set_value(f"kamra_replaced_hold:{booking_status_token(held.name)}",
			                       booking_status_token(result["reservation"]), expires_in_sec=86400)
		frappe.db.commit()  # nosemgrep: frappe-manual-commit -- persists the completed operation before returning to an external/public caller; reviewed as intentional

	name = result["reservation"]
	final_status, hold = frappe.db.get_value(
		"Reservation", name, ["status", "hold_expires_on"])
	token = booking_status_token(name)
	payment_url, wants_link = None, False
	if gateway and final_status == "Pending Payment" and advance_due > 0:
		if result.get("idempotent_replay"):
			payment_url = (_guest_folio(name) or {}).get("payment_link_url") or None
		else:
			wants_link = True  # asked for by book, out of here: the booking is saved and is not made again
	return {
		"reservation": name,
		"amount_after_tax": result["amount_after_tax"],
		"advance_due": advance_due,
		"balance_at_hotel": advance_amount(
			property, max(0.0, float(result["amount_after_tax"] or 0) - advance_due)),
		"payment_policy": policy,
		"pay_at_hotel": advance_due <= 0,
		"status": final_status,
		"needs_confirmation": bool(above),
		"confirmation_reason": _over_capacity_note(above) if above else None,
		"is_holiday": bool(q.get("is_holiday")),
		"idempotent_replay": int(result.get("idempotent_replay") or 0),
		"cleaning_fee": float(
			frappe.db.get_value("Property", property, "cleaning_fee") or 0
		),
		"security_deposit_amount": float(
			frappe.db.get_value("Property", property, "security_deposit_amount") or 0
		),
		"status_token": token,
		"payment_url": payment_url,
		"payment_expires_on": _zoned(hold) if final_status == "Pending Payment" else None,
		"payment_gateway": gateway,
		"payment_error": False,
		"wants_link": wants_link,
	}


@frappe.whitelist(allow_guest=True)
@rate_limit(limit=1200, seconds=3600)
@rate_limit_token(240)
def booking_status(token: str) -> dict:
	"""What the booking page shows a guest back from paying: the state of
	their booking and, while it is still held, the link to pay its deposit.
	Nothing about who the guest is. `expired`: the hold ran out before the
	deposit arrived (released, or about to be by expire_holds)."""
	from kamra import sold_terms
	from kamra.localization import default_currency, pack_for
	from kamra.reservation_state import HOLD_EXPIRY_NOTE

	res = _res_by_status_token(token)
	sold = sold_terms.of(res)
	total = float(res.amount_after_tax or 0)
	due, paid = float(res.advance_due or 0), float(res.advance_paid or 0)
	live = _hold_is_live(res)
	folio = _guest_folio(res.name) if live else None
	return {
		"reservation": res.name,
		"status": res.status,
		"expired": bool(
			(res.status == "Cancelled" and (res.cancellation_note or "") == HOLD_EXPIRY_NOTE)
			or (res.status in ("Pending Payment", "Held") and res.hold_expires_on and not live)),
		"property_name": frappe.get_cached_value("Property", res.property, "property_name"),
		"room_type_name": frappe.get_cached_value("Room Type", res.room_type, "room_type_name")
		if res.room_type else None,
		"check_in_date": str(res.check_in_date),
		"check_out_date": str(res.check_out_date),
		"nights": date_diff(res.check_out_date, res.check_in_date),
		"currency": (frappe.get_cached_value("Property", res.property, "currency")
		             or default_currency(pack_for(res.property))),
		"amount_after_tax": total,
		"advance_due": due,
		"advance_paid": paid,
		"balance_at_hotel": round(max(0.0, total - max(due, paid)), 2),
		"non_refundable": sold["non_refundable"],
		# as of today: what cancelling would cost once it is paid
		"late_cancel_days": sold_terms.late_cancel_days(sold, res.check_in_date),
		"hold_expires_on": _zoned(res.hold_expires_on) if live else None,
		"payment_url": (folio.payment_link_url or None) if folio else None,
		"payment_gateway": _online_payment(res.property),
	}


@frappe.whitelist(allow_guest=True, methods=["POST"])
@rate_limit(limit=20, seconds=3600)
def booking_payment_link(token: str, return_url: str = "") -> dict:
	"""A link to pay the deposit of a booking still held for it: the folio's
	own link when it is for what is left of the deposit, else a new one."""
	res = _res_by_status_token(token)
	_return_url(return_url, token)  # an unlisted origin is refused before anything
	left = _deposit_left(res)
	if not _hold_is_live(res) or left <= 0:
		frappe.throw(frappe._("This booking is no longer waiting for a payment."))
	from kamra.payments import unsettled_payment
	if unsettled_payment(res.name)["state"] in ("paid", "pending"):
		frappe.throw(frappe._("A payment for this booking is already being processed."))
	folio = _guest_folio(res.name)
	if folio and folio.payment_link_url and abs(float(folio.payment_link_amount or 0) - left) < 0.005:
		url = folio.payment_link_url
	else:
		url = _deposit_link(res.name, left, return_url)
		frappe.db.commit()  # nosemgrep: frappe-manual-commit -- persists the completed operation before returning to an external/public caller; reviewed as intentional
	return {"payment_url": url, "payment_expires_on": _zoned(res.hold_expires_on)}


# --- A change the guest-messages assistant proposed, confirmed by the holder
# (kamra.assistant_changes). The page reads the token from the address's #,
# shows the change after a GET and confirms only by POST: mail filters open
# links, they do not post forms.


def _change_refused(code: str) -> dict:
	"""403 invalid / used / expired / stale, 409 unavailable - without
	throwing, so what the request recorded (a failed change, its bell) stays."""
	frappe.local.response.http_status_code = 409 if code == "unavailable" else 403
	return {"code": code}


def _change_by_token(token: str, *, lock: bool = False):
	from kamra import assistant_changes

	return assistant_changes.by_token(token, lock=lock)


@frappe.whitelist(allow_guest=True, methods=["POST"])
@rate_limit(limit=20, seconds=3600)
def change_view(token: str) -> dict:
	"""What the holder is asked to confirm: the booking reference, their
	first name, the stay now and after, the difference, the fee, what really
	goes back (refund), the hotel's terms, the request's state and when the
	link expires. Nothing changes. POST with the token in the body: in a
	GET's query it would land in the web server's access log."""
	from kamra import assistant_changes

	doc, code = _change_by_token(token)
	if code in ("invalid", "expired", "stale"):
		return _change_refused(code)  # "used": the page shows where the request stands
	return assistant_changes.view(doc)


@frappe.whitelist(allow_guest=True, methods=["POST"])
@rate_limit(limit=20, seconds=3600)
@retry_lost_race
def change_confirm(token: str, seen_total=None, return_url: str = "") -> dict:
	"""The holder confirms (once). Re-priced now: a total other than
	seen_total comes back as price_changed with the new preview and nothing
	happens. Else applied, awaiting_payment (with the link to pay the
	difference first) or needs_staff (money back or a fee: a person)."""
	from kamra import assistant_changes

	doc, code = _change_by_token(token, lock=True)
	if code:
		return _change_refused(code)
	back = None
	if (return_url or "").strip():
		back = _return_url(return_url, booking_status_token(doc.reservation))
	with act_as(GUEST_AGENT):
		out = assistant_changes.confirm(doc, seen_total, back)
	if out.get("error"):
		return _change_refused(out["error"])
	return out


@frappe.whitelist(allow_guest=True, methods=["POST"])
@rate_limit(limit=20, seconds=3600)
def change_reject(token: str) -> dict:
	"""«It wasn't me»: the request is void and the desk's bell rings."""
	from kamra import assistant_changes

	doc, code = _change_by_token(token, lock=True)
	if code:
		return _change_refused(code)
	with act_as(GUEST_AGENT):
		return assistant_changes.holder_rejects(doc)


@frappe.whitelist(allow_guest=True)
def access_info(token: str):
	"""Guest access instructions when gates pass (precheckin token)."""
	from kamra.access import guest_access_info
	return guest_access_info(token)


@frappe.whitelist(allow_guest=True)
def check_voucher(property: str, code: str, nights: int = 1):
	"""Live promo-code feedback on the booking page. Never throws - returns
	{ok, message, discount_type, value} so the guest sees a friendly note."""
	from kamra.pricing import validate_voucher
	code = (code or "").strip()
	if not code:
		return {"ok": False, "message": "Enter a code."}
	try:
		v = validate_voucher(property, code, int(nights or 1))
	except Exception as e:
		return {"ok": False, "message": str(e)}
	from kamra.localization import money_text
	label = (f"{v.value:g}% off" if v.discount_type == "Percent"
	         else f"{money_text(property, round(v.value), short=True)} off")
	return {"ok": True, "message": f"'{v.voucher_code}' applied - {label}.",
	        "discount_type": v.discount_type, "value": float(v.value)}


@frappe.whitelist(allow_guest=True, methods=["POST"])
@rate_limit(limit=10, seconds=3600)
def hosting_enquiry(full_name: str, email: str, phone: str = "",
                    property_name: str = "", rooms: int = 0, city: str = "",
                    message: str = "", country: str = "",
                    interest: str = ""):
	"""Hosting / implementation enquiry from kamrapms.com. Stored first (a lead is
	never lost even without SMTP), then a best-effort email to the team.

	Leads are System Manager–only and purged after
	``hosting_enquiry_retention_months`` (default 24) unless status is Won.
	"""
	if not (full_name or "").strip() or not (email or "").strip():
		frappe.throw(frappe._("Name and email are required."))
	doc = frappe.get_doc({
		"doctype": "Hosting Enquiry",
		"full_name": full_name.strip()[:140],
		"email": email.strip()[:140],
		"phone": (phone or "").strip()[:40] or None,
		"property_name": (property_name or "").strip()[:140] or None,
		"rooms": int(rooms or 0),
		"city": (city or "").strip()[:80] or None,
		"country": (country or "").strip()[:80] or None,
		"interest": (interest or "").strip()[:40]
		            if (interest or "").strip() in
		            ("Hosting", "Implementation", "Support AMC", "Partnership")
		            else None,
		"message": (message or "").strip()[:2000] or None,
		"status": "New",
	})
	doc.insert(ignore_permissions=True)
	frappe.db.commit()  # nosemgrep: frappe-manual-commit -- persists the completed operation before returning to an external/public caller; reviewed as intentional
	try:
		frappe.sendmail(
			recipients=["hello@kamrapms.com"],
			subject=f"Kamra {doc.interest or 'Cloud'} enquiry: {doc.full_name}"
			        + (f" ({doc.property_name})" if doc.property_name else ""),
			message=(
				f"<p><b>{doc.full_name}</b> &lt;{doc.email}&gt;"
				+ (f" · {doc.phone}" if doc.phone else "") + "</p>"
				+ (f"<p>Property: {doc.property_name}"
				   + (f", {doc.rooms} rooms" if doc.rooms else "")
				   + (f", {doc.city}" if doc.city else "") + "</p>"
				   if doc.property_name else "")
				+ (f"<p>{doc.message}</p>" if doc.message else "")
				+ f"<p>Ref: {doc.name}</p>"
			),
		)
	except Exception:
		pass  # no SMTP yet - the enquiry is already saved
	booking_url = _demo_booking_url()
	_send_enquiry_receipt(doc, booking_url)
	return {"ok": True, "booking_url": booking_url,
	        "message": "Thanks - we'll get back to you within a day."}


def _demo_booking_url() -> str | None:
	"""The calendar link for demo calls: site_config `kamra_demo_booking_url`
	(https only), so the owner can change it without a release."""
	url = str(frappe.conf.get("kamra_demo_booking_url") or "").strip()
	return url if url.startswith("https://") else None


def _send_enquiry_receipt(doc, booking_url):
	"""Best-effort confirmation to the person who asked, with the demo booking
	link. Replies go to the team inbox."""
	from frappe.utils import escape_html
	book = (f'<p><a href="{escape_html(booking_url)}" style="display:inline-block;'
	        'padding:10px 18px;background:#0f766e;color:#fff;border-radius:6px;'
	        'text-decoration:none">Book a demo</a></p>'
	        "<p>Pick any time that suits you; it takes 30 minutes.</p>"
	        if booking_url else "")
	try:
		frappe.sendmail(
			recipients=[doc.email],
			reply_to="hello@kamrapms.com",
			subject="We've got your enquiry - Kamra PMS",
			message=(
				f"<p>Hi {escape_html(doc.full_name.split()[0])},</p>"
				"<p>Thanks for getting in touch. We've received your enquiry "
				f"(ref {escape_html(doc.name)}) and will reply within a day.</p>"
				+ ("<p>Want to see Kamra in action sooner? Book a demo with us:</p>"
				   if booking_url else "") + book
				+ "<p>Kamra PMS team<br>hello@kamrapms.com</p>"
			),
		)
	except Exception:
		pass  # no SMTP yet - the enquiry is already saved
