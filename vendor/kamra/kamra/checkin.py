"""Guided check-in - one screen per step, the property's SOP.

The steps and which of them are required come from the property's check-in
SOP (kamra.sop, "checkin"; Settings > Front desk > Check-in steps). This
module builds what each step needs, records who did each step and when, and
holds the one hard rule the server enforces: check_in refuses only while
there is no room (assign_room). Other steps the property marks required are
soft: the desk can check the guest in and finish them later (backfill).

Every step writes through the existing writer for its data: rooms through
move_reservation, deposits through the security deposit endpoints, payments
through the folio, requests through create_ticket. The step record itself
(Reservation.checkin_steps, JSON: step -> state, by, at, note) is the audit
trail, and each step also lands in the activity log under the operator who
did it.

Only the room step cannot be skipped. Soft-required steps can be skipped
with a reason, or left open and finished after check-in.
"""

from __future__ import annotations

import json
from contextlib import nullcontext

import frappe
from frappe import _
from frappe.utils import cint, flt, now_datetime, nowdate

from kamra.authz import require_perm
from kamra.guest_documents import _sharing, id_status, used_stays_count
from kamra.lost_race import ONLY_KEYS, once, retry_lost_race, stay_property
from kamra.panel_language import kept_lang
from kamra.reads import reads_only

DESK = ("Front Desk", "Night Auditor", "Kamra Agent")
# confirmations only a person at the desk can give
STAFF = ("Front Desk", "Night Auditor")

PAYERS = ("OTA prepaid", "OTA, guest pays here", "Guest", "Company", "Group")

# quick requests at check-in -> a service ticket each (subject, category, priority)
# (label, team, priority, the charge type a price is billed as - None when
# the request is never charged)
REQUEST_PRESETS = {
	"extra_bed": ("Extra bed", "Housekeeping", "Medium", "Extra Guests"),
	"wake_up_call": ("Wake-up call", "Front Desk", "Medium", None),
	"airport_drop": ("Airport drop", "Concierge", "Medium", "Taxi"),
	"dietary": ("Dietary needs", "Room Service", "Medium", None),
	"special_occasion": ("Special occasion", "Concierge", "Medium", "Misc"),
}

STAY_INFO_KEYS = ("guest_wifi_name", "guest_wifi_password", "breakfast_hours",
                  "emergency_number", "guest_info_note")


class CheckInStepsMissing(frappe.ValidationError):
	"""check_in refused: a required check-in step is not done yet."""


# ── the step list for a property ──────────────────────────────────────────

def checkin_steps(property: str) -> list[dict]:
	"""The property's check-in steps in order: its SOP template, with any
	built-in step it lacks added back at its default (a template saved
	before a step existed keeps working) and the room always required."""
	from kamra.sop import CHECKIN_ALWAYS_REQUIRED, checkin_default_steps
	# read-only: a property with no saved template uses the defaults (the
	# settings page saves one); never seed it from here, so two desks
	# opening check-ins at once don't race to insert the same template
	steps = []
	name = frappe.db.exists("DocType", "SOP Template") and frappe.db.get_value(
		"SOP Template", {"property": property, "key": "checkin", "active": 1}, "name")
	if name:
		steps = [{"step_key": s.step_key, "step_type": s.step_type, "title": s.title,
		          "instruction": s.instruction or "",
		          "prompt_to_guest": s.prompt_to_guest or "",
		          "is_blocking": 1 if s.is_blocking else 0,
		          "sequence": cint(s.sequence)}
		         for s in frappe.get_doc("SOP Template", name).steps or []]
	have = {s.get("step_key") for s in steps}
	steps = list(steps) + [s for s in checkin_default_steps(property)
	                       if s["step_key"] not in have]
	out = []
	for s in steps:
		s = dict(s)
		if s.get("step_key") in CHECKIN_ALWAYS_REQUIRED:
			s["is_blocking"] = 1
		out.append(s)
	out.sort(key=lambda s: int(s.get("sequence") or 0))
	return out


# ── per-stay record ───────────────────────────────────────────────────────

def _records(res) -> dict:
	raw = res.get("checkin_steps") if hasattr(res, "get") else None
	if not raw:
		return {}
	try:
		val = json.loads(raw)
		return val if isinstance(val, dict) else {}
	except (TypeError, ValueError):
		return {}


def record_step(res, key: str, state: str = "done", note: str | None = None,
                **extra) -> dict:
	"""Write one step's record (who, when) and the matching activity-log
	row. `extra` holds non-secret details for the record only."""
	recs = _records(res)
	rec = {"state": state, "by": frappe.session.user,
	       "at": str(now_datetime())}
	if note:
		rec["note"] = str(note)[:280]
	rec.update({k: v for k, v in extra.items() if v not in (None, "")})
	recs[key] = rec
	payload = json.dumps(recs, sort_keys=True, default=str)
	frappe.db.set_value("Reservation", res.name, "checkin_steps", payload,
	                    update_modified=False)
	res.checkin_steps = payload
	from kamra.savings import log_action
	what = "skipped" if state == "skipped" else "done"
	log_action(f"checkin_{key}", "Reservation", res.name, res.property,
	           rationale=f"Check-in step {key} {what} for {res.guest_name}"
	                     + (f": {str(note)[:140]}" if note else ""))
	return rec


# ── context ───────────────────────────────────────────────────────────────

def _symbol(property: str) -> str:
	from kamra.localization import pack_for
	prop = frappe.get_cached_doc("Property", property)
	return pack_for(property).locale(prop).get("currency_symbol", "")


def _has_id_number(pack, guest) -> bool:
	"""A number the desk can read. One masked when an earlier stay discarded it
	is not a document, unless that is how the country keeps it (India: Aadhaar)."""
	number = (guest.get("id_number") or "") if guest else ""
	if "•" not in number:
		return bool(number)
	from kamra.localization import store_id_number
	return store_id_number(pack, guest.get("id_type"), number) == number


def _has_id_photo(res, guest) -> bool:
	return bool(res.get("id_document") or guest and guest.get("id_file"))


def _ids(res, guest) -> dict:
	"""Whose ID is still missing, under the country's register rules: a
	minor is recorded by name and age only unless the pack keeps their ID."""
	from kamra.localization import is_minor, minor_id_needed, pack_for
	pack = pack_for(res.property)
	missing = []
	primary_ok = _has_id_number(pack, guest) or _has_id_photo(res, guest)
	if not primary_ok:
		missing.append(res.guest_name or _("the guest"))
	occupants, adults_named = [], 1
	for o in res.get("occupants") or []:
		# a blank age is stored as 0: it means not given, not a baby
		age = o.age or None
		minor = is_minor(pack, age)
		adults_named += 0 if minor else 1
		exempt = minor and not minor_id_needed(pack, o.nationality)
		has = bool(o.id_number or o.get("id_file"))
		if not exempt and not has:
			missing.append(o.full_name)
		occupants.append({
			"row": o.name, "full_name": o.full_name, "age": age,
			"guest_stated_age": o.get("guest_stated_age") or None,
			"date_of_birth": str(o.get("date_of_birth") or "") or None,
			"gender": o.gender, "nationality": o.nationality, "id_type": o.id_type,
			"id_number": _mask(o.id_number), "has_id": has, "exempt": exempt,
			"has_photo": bool(o.get("photo")),
		})
	# every adult on the booking is in the register, by name and ID
	unnamed = max(0, cint(res.adults) - adults_named)
	if unnamed:
		missing.append(_("1 more adult") if unnamed == 1
		               else _("{0} more adults").format(unnamed))
	status = res.get("precheckin_status") or "Not Started"
	return {
		"ok": not missing,
		"missing": missing,
		"online": status in ("Submitted", "Verified"),
		"precheckin_status": status,
		"precheckin_on": str(res.precheckin_on) if res.get("precheckin_on") else None,
		"occupants": occupants,
	}


def _mask(value: str | None) -> str | None:
	if not value:
		return value
	v = str(value)
	return v if len(v) <= 4 else "•" * (len(v) - 4) + v[-4:]


def _billing(res) -> dict:
	"""Who pays, as the booking says it - the desk confirms or corrects."""
	from kamra.channel_payments import ENDED, card_pending, paid_there
	from kamra.folio import paid_by_group
	company_name = rules = None
	if res.get("company"):
		company_name = frappe.db.get_value("Corporate Account", res.company,
		                                   "company_name") or res.company
		rules = [{"charge_type": r.charge_type, "pay_by": r.pay_by}
		         for r in frappe.get_doc("Corporate Account", res.company)
		         .get("billing_rules") or []]
	group_name = master = None
	by_group = paid_by_group(res)
	if res.get("group_booking"):
		group_name = frappe.db.get_value("Group Booking", res.group_booking,
		                                 "group_name") or res.group_booking
		master = frappe.db.get_value(
			"Folio", {"group_booking": res.group_booking, "folio_type": "Group"},
			"name")
		group = frappe.db.get_value("Group Booking", res.group_booking,
		                            ["company", "master_reservation"], as_dict=True)
		if not (group.company or group.master_reservation or by_group):
			master = None  # its bill pays no room: the guest does
	is_ota = res.source == "OTA" or bool(res.get("ota_ref"))
	# the platform was paid for this room: nobody else of its group pays it (folio.target_folio)
	platform = res.get("group_booking") and paid_there(res)
	if (master or by_group) and not platform:  # its bill may not be open yet: the first charge or payment on it opens it
		payer = "Group"
	elif res.get("company") and not platform:
		payer = "Company"
	elif is_ota:
		payer = "OTA, guest pays here" if res.get("is_pay_at_hotel") else "OTA prepaid"
	else:
		payer = "Guest"
	# the figures of the booking's page and Today, never worked out here: only the
	# security deposit is apart, for this screen shows it on its own line
	from kamra.api import _stay_balance
	from kamra.channel_payments import collection, paid_outside_shown
	# and what the desk took outside the bills (Caja Mayor) paid, as they count it (D-HR-172)
	money = paid_outside_shown({res.name: _stay_balance(res.name, deposit_apart=True)})[res.name]
	balance = flt(money["due"]) if res.status in ENDED else max(0.0, flt(money["due"]))
	# the part of it that is charged to the platform's virtual card, never to the guest
	card = card_pending(res.name, res.status, res.get("ota_collect"), money)
	# what goes back to the guest, as the booking's page says it: with "left to pay" at 0, nothing here said it (95B)
	said = collection(res, _stay_balance(res.name)) or {}
	outside = money.get("outside") or {}
	left = outside.get("over") or {}
	labels = {
		"OTA prepaid": _("{0} has collected the room. Extras are paid by the guest.").format(
			res.get("channel") or _("The OTA")),
		"OTA, guest pays here": _("{0} booking. The guest pays the hotel.").format(
			res.get("channel") or _("OTA")),
		"Guest": _("The guest pays."),
		"Company": _("{0} pays as agreed; the rest is paid by the guest.").format(
			company_name or _("The company")),
		"Group": _("The group account {0} pays as agreed.").format(group_name or ""),
	}
	if card > 0.009:
		from kamra.localization import Amount, money_locale
		labels[payer] = _("The guest paid {0}. Charge {1}{2:,.2f} to the virtual card, not to the guest.").format(
			res.get("channel") or _("The OTA"), _symbol(res.property), Amount(card, money_locale(res.property)))
	return {
		"payer": payer,
		"payer_label": labels[payer],
		"source": res.source, "channel": res.get("channel"),
		"ota_ref": res.get("ota_ref"),
		"pay_at_hotel": 1 if res.get("is_pay_at_hotel") else 0,
		"company": res.get("company"), "company_name": company_name,
		"billing_rules": rules or [],
		"group_booking": res.get("group_booking"), "group_name": group_name,
		"group_master_folio": master,
		"stay_total": flt(money["total"]), "advance_paid": flt(money["paid"]), "balance_due": balance,
		"card_due": card,
		# who else pays part of it, and what of it is for the rest of its group
		"covered": flt(money.get("covered")), "covered_by": money.get("covered_by"),
		"for_others": flt(money.get("for_others")), "group_owes": flt(money.get("group_owes")),
		"options": list(PAYERS),
		# who collects a channel booking (HR-380, kamra.channel_payments):
		# is_pay_at_hotel follows it, so the payer above already does
		"collector": res.get("ota_collect") or None,
		"charge_from": str(res.ota_charge_from) if res.get("ota_charge_from") else None,
		"free_cancel_until": str(res.ota_free_cancel_until)
		if res.get("ota_free_cancel_until") else None,
		"collection": said if max(flt(said.get("refund")), flt(said.get("guest_refund"))) > 0.009 else None,
		"left_outside": {"amount": left["amount"], "by": left.get("by") or outside.get("by")}
		if flt(left.get("amount")) > 0.009 else None,
	}


def _room(res) -> dict:
	from kamra.kamra.doctype.reservation.reservation import (
		entire_place_rooms, uses_member_rooms)
	out = {"room": res.room, "room_number": None, "housekeeping_status": None,
	       "entire_place": None,
	       "room_type": res.room_type,
	       "room_type_name": frappe.db.get_value("Room Type", res.room_type,
	                                             "room_type_name"),
	       "assigned_by": res.get("room_assigned_by"),
	       "assigned_at": str(res.room_assigned_at) if res.get("room_assigned_at") else None}
	if res.room:
		r = frappe.db.get_value("Room", res.room,
		                        ["room_number", "housekeeping_status"], as_dict=True) or {}
		out["room_number"] = r.get("room_number") or res.room
		out["housekeeping_status"] = r.get("housekeeping_status")
	elif uses_member_rooms(res.property, res.room_type):
		out["entire_place"] = [r.room_number or r.name for r in
		                       entire_place_rooms(res.property, res.room_type)]
	return out


def _free_rooms(res) -> list[dict]:
	"""Rooms of the booked type the guest can go into now - clean first."""
	if res.status != "Confirmed":
		return []
	from kamra.api import free_rooms
	start = early_arrival_to(res) or str(res.check_in_date)  # early, the room is slept in from today, not from the booked date
	rank = {"Inspected": 0, "Clean": 1, "Dirty": 3}
	rows = [{"name": r["name"], "room_number": r["room_number"],
	         "housekeeping_status": r["housekeeping_status"]}
	        for r in free_rooms(res.property, res.room_type,
	                                 start, str(res.check_out_date),
	                                 group_booking=res.group_booking, ready_now=1)
	        if r["name"] != res.room]
	rows.sort(key=lambda r: (rank.get(r["housekeeping_status"] or "", 2),
	                         len(str(r["room_number"])), str(r["room_number"])))
	return rows


def _deposit(res) -> dict:
	from kamra.deposit import deposit_satisfied, deposit_state
	from kamra.group_deposit import deposit_state as advance_state
	sec = deposit_state(res)
	adv = advance_state(res)
	sec_applies = flt(sec.get("required")) > 0 and sec.get("status") != "None"
	# not what the main room of its group still pays for it: that is asked of the main room
	adv_due = flt(adv.get("own_due", adv.get("due"))) if adv.get("can_take") else 0.0
	if adv_due > 0.009:  # the only time its card is shown (CheckInDialog)
		from kamra.guest_pays import with_guest_pays
		adv = with_guest_pays(res, adv)
	return {
		"applies": bool(sec_applies or adv_due > 0.009),
		# done when nothing is left to take: an advance still owed is money too
		"satisfied": deposit_satisfied(res.name) and adv_due <= 0.009,
		"security": sec,
		"advance": adv,
		"security_due": flt(sec.get("due")) if sec_applies else 0.0,
		"advance_due": adv_due,
	}


def stay_info(property: str) -> dict:
	from kamra.settings import get_setting
	vals = {k: get_setting(property, k) or "" for k in STAY_INFO_KEYS}
	vals["checkout_time"] = str(get_setting(property, "checkout_time") or "")[:5]
	vals["configured"] = any(vals[k] for k in STAY_INFO_KEYS)
	return vals


def _keys(res) -> dict:
	from kamra.door_lock import get_adapter
	adapter = get_adapter(res.property)
	return {
		"count": cint(res.get("key_count")),
		"cards": res.get("key_cards") or "",
		"issued_by": res.get("keys_issued_by"),
		"issued_at": str(res.keys_issued_at) if res.get("keys_issued_at") else None,
		"adapter": adapter.key, "adapter_label": adapter.label,
		"manual": adapter.key == "manual",
	}


def build_context(res, room_override: str | None = None) -> dict:
	guest = frappe.get_doc("Guest", res.guest) if res.guest else None
	billing = _billing(res)
	room = _room(res)
	if room_override and not room["room_number"]:
		room["room_number"] = frappe.db.get_value(
			"Room", room_override, "room_number") or room_override
	deposit = _deposit(res)
	records = _records(res)
	payer = (records.get("billing_check") or {}).get("payer") or billing["payer"]
	held = flt(deposit["security"].get("held"))
	from kamra.localization import money_locale

	return {
		"currency_symbol": _symbol(res.property),
		"money_locale": money_locale(res.property),
		"records": records,
		"ids": _ids(res, guest),
		"billing": billing,
		"room": room,
		"deposit": deposit,
		"grc": _grc(res, records),
		"keys": _keys(res),
		"stay_info": stay_info(res.property),
		"special_requests": res.get("special_requests") or "",
		"room_charges": {
			"allowed": bool(cint(res.get("room_charges_allowed")
			                     if res.get("room_charges_allowed") is not None else 1)),
			"recommend_block": payer == "OTA prepaid" and held <= 0.009,
		},
		"_guest": guest,
	}


def _grc(res, records: dict) -> dict:
	"""The registration card: signed as it prints now, and the guest's own card it declares (kamra.guest_card).
	`again`: what was signed before arriving did not have it."""
	from kamra.guest_card import covers, declared, signed
	card = declared(res)
	done = (records.get("registration_card") or {}).get("state") == "done"
	return {"signed": signed(res, card, records), "card": card,
	        # one already in the house and signed is not asked again for what was paid since
	        "again": bool(card) and not covers(res, card, records) and (res.status == "Confirmed" or not done)}


def evaluate(res, room_override: str | None = None) -> tuple[list[dict], dict]:
	from kamra.sop import evaluate_checkin_step
	ctx = build_context(res, room_override)
	steps = [evaluate_checkin_step(
		{"step_key": s.get("step_key") or "", "step_type": s.get("step_type") or "confirm",
		 "title": s.get("title") or "", "instruction": s.get("instruction") or "",
		 "prompt_to_guest": s.get("prompt_to_guest") or "",
		 "is_blocking": 1 if cint(s.get("is_blocking")) else 0,
		 "sequence": cint(s.get("sequence"))}, ctx)
		for s in checkin_steps(res.property)]
	return steps, ctx


def hard_missing(steps: list[dict]) -> list[dict]:
	"""Steps that refuse check_in: only the room (no room, no stay)."""
	from kamra.sop import CHECKIN_ALWAYS_REQUIRED
	return [s for s in steps
	        if s.get("step_key") in CHECKIN_ALWAYS_REQUIRED
	        and s.get("relevant") and s.get("state") != "done"]


def soft_pending(steps: list[dict]) -> list[dict]:
	"""Property-marked required steps still open — warn and backfill later;
	they do not refuse check_in."""
	from kamra.sop import CHECKIN_ALWAYS_REQUIRED
	return [s for s in steps
	        if s.get("is_blocking") and s.get("relevant") and s.get("state") != "done"
	        and s.get("step_key") not in CHECKIN_ALWAYS_REQUIRED]


def missing_required(steps: list[dict]) -> list[dict]:
	"""What still blocks check_in (room only). Kept name for callers."""
	return hard_missing(steps)


def assert_ready(res, room: str | None = None) -> None:
	"""check_in's hard gate: a room must be assigned. Other required steps
	are soft — check_in goes through and the desk finishes them later.
	Turned off only by server code (frappe.flags), never by a request."""
	if frappe.flags.kamra_checkin_steps_off:
		return
	steps, _ctx = evaluate(res, room_override=room)
	todo = hard_missing(steps)
	if todo:
		frappe.throw(
			_("Assign a room before check-in."),
			exc=CheckInStepsMissing, title=_("Check-in not finished"))


def early_arrival_to(res) -> str | None:
	"""The date a Confirmed stay booked to arrive after today moves to when
	it checks in now: today, the later of the hotel's business date and
	its day (hotel_today: before the close, the night that is ending). None when it is not early, or under the server-only
	steps-off flag (evals that check in stays dated years ahead)."""
	if res.status != "Confirmed" or frappe.flags.kamra_checkin_steps_off:
		return None
	from kamra.business_date import get_business_date, hotel_today
	today = max(get_business_date(res.property), hotel_today(res.property, nowdate()))
	return today if str(res.check_in_date) > today else None


def after_check_in(res) -> dict | None:
	"""Called by check_in once the guest is in: a connected lock system
	makes the keys the desk recorded in the Keys step. The manual adapter
	needs nothing here (staff already encoded the cards)."""
	count = cint(res.get("key_count"))
	if not count or not res.room:
		return None
	from kamra.door_lock import get_adapter
	adapter = get_adapter(res.property)
	if adapter.key == "manual":
		return None
	return _call_adapter(adapter, res, count)


def _call_adapter(adapter, res, count: int) -> dict:
	from kamra.door_lock import KeyRequest
	from kamra.settings import get_setting
	out_time = str(get_setting(res.property, "checkout_time") or "11:00")[:5]
	req = KeyRequest(
		property=res.property, reservation=res.name, room=res.room,
		room_number=frappe.db.get_value("Room", res.room, "room_number") or res.room,
		valid_from=str(now_datetime().replace(microsecond=0)),
		valid_to=f"{res.check_out_date} {out_time}:00",
		key_count=count, guest_name=res.guest_name)

	def make() -> tuple[bool, object]:
		try:
			result = adapter.issue_key(req)
			return bool(result.ok), result
		except Exception:
			from kamra.privacy import guest_traceback
			return False, guest_traceback(res)

	# a request made again after a lost race gets the keys it already made
	_made, result = once(("keys", adapter.key, res.name, res.room, count), make, only=ONLY_KEYS)
	if isinstance(result, str):
		# a connector must not break check-in; the desk sees the message
		frappe.log_error(title=f"Door lock {adapter.key} issue_key failed", message=result)
		return {"ok": False, "adapter": adapter.key, "manual": False,
		        "message": _("The lock system did not answer. Make the keys at the encoder.")}
	from kamra.savings import log_action
	log_action("issue_keys", "Reservation", res.name, res.property,
	           rationale=f"{count} key(s) via {adapter.key}: "
	                     f"{'ok' if result.ok else 'failed'}")
	return {"ok": bool(result.ok), "adapter": result.adapter,
	        "manual": bool(result.manual), "message": result.message,
	        "key_ids": list(result.key_ids or [])}


# ── endpoints ─────────────────────────────────────────────────────────────

def _res(reservation: str):
	res = frappe.get_doc("Reservation", reservation)
	from kamra.crs import assert_property_access
	assert_property_access(res.property)
	return res


def _open(res):
	if res.status not in ("Confirmed", "Checked In"):
		frappe.throw(_("Only a confirmed or in-house stay has check-in steps (this one is {0}).")
		             .format(_(res.status, context="reservation status").lower()))


def _step(res, key: str) -> dict:
	for s in checkin_steps(res.property):
		if s.get("step_key") == key:
			return s
	frappe.throw(_("{0} is not a check-in step at this property.").format(key))
	return {}  # unreachable: frappe.throw always raises


@frappe.whitelist()
@require_perm("Reservation", "check_in_out")
@reads_only
def checkin_flow(reservation: str):
	"""Everything the guided check-in shows, in one round trip: the steps
	(required or optional, done, skipped or to do, and who did them), plus
	what each step screen needs."""
	res = _res(reservation)
	steps, ctx = evaluate(res)
	guest = ctx.pop("_guest")
	return _flow_payload(res, steps, ctx, guest)


def _till(property: str) -> dict:
	from kamra.cashier import till_state
	return till_state(property)


def _flow_payload(res, steps, ctx, guest) -> dict:
	from kamra.id_documents import documents_on_file
	from kamra.localization import (
		default_nationality,
		front_desk_vocabulary,
		guest_residence,
		home_country_iso3,
		invoice_currency,
		is_foreign_national,
		pack_for,
	)
	residence = guest_residence(pack_for(res.property), res.name)
	id_photo = _has_id_photo(res, guest)
	id_on_file = _has_id_number(pack_for(res.property), guest) or id_photo
	return {
		"reservation": {
			"name": res.name, "status": res.status,
			"guest": res.guest, "guest_name": res.guest_name,
			"room_type": res.room_type,
			"check_in_date": str(res.check_in_date),
			"check_out_date": str(res.check_out_date),
			"nights": res.nights, "adults": res.adults, "children": res.children,
			"vip": cint(guest.get("vip")) if guest else 0,
			"source": res.source, "special_requests": res.get("special_requests") or "",
			"checked_in_by": res.get("checked_in_by"),
			"checked_in_at": str(res.checked_in_at) if res.get("checked_in_at") else None,
		},
		"guest": {
			"name": guest.name if guest else None,
			"full_name": guest.full_name if guest else res.guest_name,
			"phone": guest.get("phone") if guest else None,
			"email": guest.get("email") if guest else None,
			"nationality": guest.get("nationality") if guest else None,
			"id_type": guest.get("id_type") if guest else None,
			"id_number": _mask(guest.get("id_number")) if guest else None,
			"id_on_file": id_on_file,
			# another stay is on this profile: any other number is another person's
			"shared": bool(guest and _sharing(res)),
			"id_photo_on_file": id_photo,
			# what the profile already holds, so the desk can reuse it instead
			# of asking again; warnings only, never a reason to stop a check-in
			"id_expiry_date": str(guest.get("id_expiry_date") or "") or None if guest else None,
			"id_status": id_status(guest.get("id_expiry_date"), id_on_file)
			if guest else "none",
			"id_used_count": used_stays_count(guest.name) if guest else 0,
			"has_photo": bool(guest and guest.get("photo")),
			# a foreign national's visa / entry document (India Form C: visa or OCI)
			"foreign": is_foreign_national(pack_for(res.property),
			                               guest.get("nationality") if guest else None),
			# what counts as the home nationality, so the desk can show the
			# visa fields as soon as a foreign nationality is typed
			"home_nationality": [x for x in (default_nationality(pack_for(res.property)),
			                                 home_country_iso3(pack_for(res.property))) if x],
			"visa_type": guest.get("visa_type") if guest else None,
			# passport-grade PII: mask like id_number (last four only)
			"visa_number": _mask(guest.get("visa_number")) if guest else None,
			"visa_expiry_date": str(guest.get("visa_expiry_date") or "") or None if guest else None,
			"visa_status": id_status(guest.get("visa_expiry_date"), bool(
				guest.get("visa_number") or guest.get("visa_file") or guest.get("visa_type")))
			if guest else "none",
			"visa_on_file": bool(guest and guest.get("visa_file")),
			# Verify & Discard refuses a visa photo on the profile; hide the upload
			"keeps_id_images": (frappe.db.get_value("Property", res.property, "id_retention")
			                    or "Store") != "Verify & Discard",
			"gender": guest.get("gender") if guest else None,
			"date_of_birth": str(guest.get("date_of_birth") or "") or None if guest else None,
			"address": ", ".join(x for x in [guest.get("address_line"), guest.get("city")]
			                     if x) if guest else "",
		},
		"documents": documents_on_file(res),
		"vocabulary": front_desk_vocabulary(pack_for(res.property)),
		"steps": steps,
		# where the guest lives, where the country taxes by it: the check-in
		# cannot go on without it there (the pack refuses it)
		"residence": residence,
		# the currency the tax invoice goes out in, where the pack lets the desk
		# pick it (kamra.localization.invoice_currency); kamra.api.check_in
		# takes the pick
		"invoice_currency": invoice_currency(pack_for(res.property), res.name),
		"missing_required": [s["step_key"] for s in hard_missing(steps)]
		+ (["residence"] if residence and residence.get("missing") else []),
		"pending_backfill": [
			{"step": s["step_key"], "title": s["title"], "tip": s.get("tip") or ""}
			for s in soft_pending(steps)],
		"rooms": _free_rooms(res) if not res.room else [],
		# booked to arrive after today: check_in moves the arrival here
		"early_arrival_to": early_arrival_to(res),
		"request_presets": [{"key": k, "label": v[0], "priced": bool(v[3])}
		                    for k, v in REQUEST_PRESETS.items()],
		# the deposit step takes money: is the operator's till open, or can
		# they open it here (kamra.cashier.open_session)
		"till": _till(res.property),
		**{k: v for k, v in ctx.items() if k != "records"},
		"records": ctx["records"],
	}


@frappe.whitelist()
@require_perm("Folio", "view_folio")
def check_in_readiness(reservation: str):
	"""Read-only: which check-in steps are done, whether check_in would go
	through now (room assigned), and which soft-required steps are still
	open to finish later. Agents read this; they cannot do the desk's
	steps for it."""
	res = _res(reservation)
	steps, _ctx = evaluate(res)
	hard = hard_missing(steps)
	soft = soft_pending(steps)
	return {
		"reservation": res.name, "status": res.status,
		"ready": res.status == "Confirmed" and not hard,
		"missing_required": [{"step": s["step_key"], "title": s["title"], "tip": s["tip"]}
		                     for s in hard],
		"pending_backfill": [{"step": s["step_key"], "title": s["title"], "tip": s["tip"]}
		                     for s in soft],
		"steps": [{"step": s["step_key"], "title": s["title"],
		           "required": s["is_blocking"], "applies": s["relevant"],
		           "state": s["state"], "done_by": s.get("done_by"),
		           "done_at": s.get("done_at")} for s in steps],
	}


@frappe.whitelist(methods=["POST"])
@require_perm("Reservation", "guided_check_in")
@retry_lost_race(turn=stay_property)
def complete_checkin_step(reservation: str, step: str, note: str | None = None):
	"""The desk marks a step done (a confirm-only step, or the review of
	what the guest sent online). Refused while what the step stands for is
	not true yet - an ID still missing, a deposit not taken."""
	res = _res(reservation)
	_open(res)
	_step(res, step)
	steps, _ctx = evaluate(res)
	ev = next(s for s in steps if s["step_key"] == step)
	if not ev.get("facts_ok"):
		frappe.throw(ev.get("tip") or _("This step is not finished yet."))
	if step in ("billing_check", "room_charges", "keys", "guest_requests"):
		frappe.throw(_("Use the {0} screen for this step.").format(_(ev["title"])))
	record_step(res, step, "done", note=note)
	return checkin_flow(reservation)


@frappe.whitelist(methods=["POST"])
@require_perm("Reservation", "guided_check_in")
@retry_lost_race(turn=stay_property)
def skip_checkin_step(reservation: str, step: str, reason: str | None = None):
	"""Skip a step to finish later. Only the room cannot be skipped."""
	from kamra.sop import CHECKIN_ALWAYS_REQUIRED
	res = _res(reservation)
	_open(res)
	s = _step(res, step)
	if (s.get("step_key") or step) in CHECKIN_ALWAYS_REQUIRED:
		frappe.throw(_("{0} cannot be skipped — assign a room first.")
		             .format(_(s.get("title") or step)))
	note = (reason or "").strip() or _("Backfill after check-in", lang=kept_lang())
	record_step(res, step, "skipped", note=note)
	return checkin_flow(reservation)


@frappe.whitelist(methods=["POST"])
@require_perm("Reservation", "guided_check_in")
@retry_lost_race(turn=stay_property)
def save_guest_details(reservation: str, phone: str | None = None,
                       email: str | None = None, id_type: str | None = None,
                       id_number: str | None = None,
                       nationality: str | None = None,
                       date_of_birth: str | None = None,
                       gender: str | None = None,
                       id_expiry_date: str | None = None,
                       address_line: str | None = None,
                       city: str | None = None,
                       residence_country: str | None = None,
                       visa_type: str | None = None,
                       visa_number: str | None = None,
                       visa_expiry_date: str | None = None):
	"""Correct the primary guest's contact and ID details at the desk, or
	keep what an ID scan read. Only what is passed changes; an ID type must
	be one the country recognises. residence_country: where the guest lives,
	where the country taxes by it (kamra.localization). A foreign guest's visa
	(or India OCI card) is kept beside the ID — types come from the country pack."""
	res = _res(reservation)
	_open(res)
	if not res.guest:
		frappe.throw(_("This booking has no guest profile."))
	from kamra.localization import validate_id_type, validate_visa_type
	changes = {}
	if phone is not None:
		changes["phone"] = phone.strip() or None
	if email is not None:
		changes["email"] = email.strip() or None
	if nationality is not None:
		changes["nationality"] = nationality.strip() or None
	from frappe.utils import getdate
	for field, value in (("date_of_birth", date_of_birth), ("id_expiry_date", id_expiry_date),
	                     ("visa_expiry_date", visa_expiry_date)):
		if value:
			changes[field] = str(getdate(value))
	if visa_type is not None:
		if visa_type:
			validate_visa_type(res.property, visa_type)
		changes["visa_type"] = visa_type or None
	if visa_number is not None and visa_number.strip():
		# empty means keep what is on file; bullets are a masked re-send
		raw = visa_number.strip()
		if "•" not in raw:
			changes["visa_number"] = raw[:140]
	# Data fields hold 140 characters; an Aadhaar address can run longer
	for field, value in (("address_line", address_line), ("city", city)):
		if value and value.strip():
			changes[field] = value.strip()[:140]
	if gender in ("Male", "Female", "Other"):
		changes["gender"] = gender
	if id_type:
		if id_type != frappe.db.get_value("Guest", res.guest, "id_type"):
			validate_id_type(res.property, id_type)
		changes["id_type"] = id_type
	if id_number is not None and id_number.strip():
		from kamra import localization as loc
		stored = loc.store_id_number(loc.pack_for(res.property),
		                           id_type or frappe.db.get_value("Guest", res.guest, "id_type"),
		                           id_number)
		if stored is not None:
			changes["id_number"] = stored
		elif "•" not in id_number:
			changes["id_number"] = id_number.strip()
	# the profile may be another room's too: its document stays there
	from kamra.guest_documents import own_profile
	was = res.guest
	own_profile(res, changes, residence_country, at_desk=True)
	moved = res.guest != was
	current = frappe.db.get_value("Guest", res.guest, list(changes), as_dict=True) \
		if changes else {}
	changes = {k: v for k, v in changes.items() if (current or {}).get(k) != v}
	if changes:
		# field names only: the activity log never holds the ID number itself
		changed = ", ".join(sorted(changes))
		frappe.db.set_value("Guest", res.guest, changes)
		from kamra.savings import log_action
		log_action("guest_details", "Reservation", res.name, res.property,
		           rationale=f"Desk updated {changed}")
	if residence_country is not None:
		from kamra import localization as loc
		loc.save_residence_country(loc.pack_for(res.property), res.guest, residence_country)
	if moved or {"id_type", "id_number", "nationality"} & set(changes):
		from kamra.localization import guest_document_changed
		guest_document_changed(guest=res.guest)
	return price_by_document(reservation)


@frappe.whitelist(methods=["POST"])
@require_perm("Reservation", "guided_check_in")
@retry_lost_race(turn=stay_property)
def price_by_document(reservation: str):
	"""Where the tax goes by the guest's document, the booking's price with the
	one the hotel has now, before "Who pays" (kamra.localization): what was said
	when booking may have been another, or nothing. Returns the flow."""
	res = _res(reservation)
	_open(res)
	if res.status == "Confirmed":
		from kamra import localization as loc
		loc.price_by_document(loc.pack_for(res.property), reservation)
		_follow_new_total(reservation, res)
	return checkin_flow(reservation)


def _follow_new_total(reservation: str, was) -> None:
	"""What the booking page asked for and the payment links already sent follow
	the booking's new total (`was`: the booking before)."""
	from kamra.api import _advance_with_total
	from kamra.payments import annul_outdated_links
	res = frappe.get_doc("Reservation", reservation)
	if abs(flt(res.amount_after_tax) - flt(was.amount_after_tax)) < 0.005:
		return
	due = _advance_with_total(res, flt(was.amount_after_tax), flt(was.tax_amount))
	if due is not None and abs(due - flt(res.advance_due)) >= 0.005:
		res.db_set("advance_due", due)
	annul_outdated_links(res, was.amount_after_tax)


@frappe.whitelist(methods=["POST"])
@require_perm("Reservation", "guided_check_in")
@retry_lost_race(turn=stay_property)
def confirm_billing(reservation: str, payer: str, note: str | None = None):
	"""The desk confirms who pays (OTA, guest, company, group)."""
	res = _res(reservation)
	_open(res)
	if payer not in PAYERS:
		frappe.throw(_("Pick who pays: {0}.").format(", ".join(_(p) for p in PAYERS)))
	if payer == "Company" and not res.get("company"):
		frappe.throw(_("This booking has no company. Add the company to the booking first."))
	if payer == "Group" and not res.get("group_booking"):
		frappe.throw(_("This booking is not part of a group."))
	record_step(res, "billing_check", "done", note=note, payer=payer)
	return checkin_flow(reservation)


@frappe.whitelist(methods=["POST"])
@require_perm("Reservation", "guided_check_in")
@retry_lost_race(turn=stay_property)
def assign_checkin_room(reservation: str, room: str | None = None):
	"""Keep the assigned room, or put the guest in another free room of
	the booked type. Upgrades and downgrades (a different type, maybe a
	new price) go through the room move screen (room_move_preview +
	move_reservation), which also records who assigned the room."""
	res = _res(reservation)
	_open(res)
	if res.status != "Confirmed":
		frappe.throw(_("The guest is already in house. Use Room move to change rooms."))
	if room and room != res.room:
		new_type = frappe.db.get_value("Room", room, "room_type")
		if new_type != res.room_type:
			frappe.throw(_("That room is another type. Use Upgrade or change type, so the price is shown first."))
		from kamra.api import move_reservation
		move_reservation(reservation, room, reason="Assigned at check-in")
		res.reload()
	if not res.room:
		ctx_room = _room(res)
		if not ctx_room.get("entire_place"):
			frappe.throw(_("Pick a room first."))
	number = frappe.db.get_value("Room", res.room, "room_number") if res.room else None
	record_step(res, "assign_room", "done",
	            note=_("Room {0}", lang=kept_lang()).format(number) if number else _("Whole place", lang=kept_lang()),
	            room=res.room)
	return checkin_flow(reservation)


@frappe.whitelist(methods=["POST"])
@require_perm("Reservation", "guided_check_in")
@retry_lost_race(turn=stay_property)
def sign_registration_card(reservation: str, signature: str | None = None,
                           on_paper: int = 0):
	"""The guest signs the registration card on screen (stored like the
	online signature) or on the printed card (on_paper=1)."""
	res = _res(reservation)
	_open(res)
	signed = bool(signature and str(signature).startswith("data:image"))
	if not signed and not cint(on_paper):
		frappe.throw(_("Have the guest sign on screen, or tick that they signed the printed card."))
	from kamra.guest_card import declared
	card = declared(res)
	if card and card["ask"]:  # what they sign names the card they paid with
		frappe.throw(_("Type the 4 numbers."))
	# before the signature is written: the card opened to sign shows the one it had, and with it the text of that one
	from kamra.guest_card import copies
	copy = copies(res, card)
	if signed:
		if len(signature) > 400_000:
			frappe.throw(_("That signature image is too large."))
		frappe.db.set_value("Reservation", res.name, {
			"precheckin_signature": signature, "precheckin_consent": 1,
		}, update_modified=False)
		res.precheckin_signature = signature
	record_step(res, "registration_card", "done",
	            note=_("Signed on screen", lang=kept_lang()) if signed else _("Signed on paper", lang=kept_lang()),
	            method="screen" if signed else "paper",
	            copy=copy or None if signed else None,  # whose ID what they signed lets the hotel copy
	            **({"cards": card["cards"]} if card and card["cards"] else {}))
	return checkin_flow(reservation)


@frappe.whitelist(methods=["POST"])
@require_perm("Reservation", "guided_check_in")
@retry_lost_race(turn=stay_property)
def issue_keys(reservation: str, key_count: int = 1,
               key_cards: str | None = None):
	"""Record the keys handed to the guest, and who handed them. With a
	connected lock system the keys are made by it as soon as the guest is
	checked in (now, if already in house); with no lock system the desk
	encodes the cards at the encoder and notes the card numbers here."""
	res = _res(reservation)
	_open(res)
	count = cint(key_count)
	if count < 1 or count > 10:
		frappe.throw(_("Keys: between 1 and 10."))
	cards = (key_cards or "").strip()[:280] or None
	now = now_datetime()
	frappe.db.set_value("Reservation", res.name, {
		"key_count": count, "key_cards": cards,
		"keys_issued_by": frappe.session.user, "keys_issued_at": now,
	}, update_modified=False)
	res.key_count, res.key_cards = count, cards
	from kamra.door_lock import get_adapter
	adapter = get_adapter(res.property)
	result = None
	if adapter.key == "manual":
		number = frappe.db.get_value("Room", res.room, "room_number") if res.room else ""
		result = {"ok": True, "adapter": "manual", "manual": True,
		          "message": _("Encode {0} key card(s) for room {1} at the encoder.")
		          .format(count, number or "")}
	elif res.status == "Checked In" and res.room:
		result = _call_adapter(adapter, res, count)
	record_step(res, "keys", "done", note=_("{0} key(s)", lang=kept_lang()).format(count),
	            count=count, adapter=adapter.key)
	out = checkin_flow(reservation)
	out["key_result"] = result
	return out


def _request_tax_rate(res, charge_type: str) -> float:
	"""An extra bed is taxed as the room it is in (that night's rate);
	a taxi or other service at the country pack's services rate."""
	if charge_type == "Extra Guests":
		from kamra.business_date import get_business_date
		from kamra.folio import _nightly_gst
		return _nightly_gst(res, get_business_date(res.property))
	from kamra.localization import pack_for, services_tax_rate
	return services_tax_rate(pack_for(res.property), res.property)


@frappe.whitelist(methods=["POST"])
@require_perm("Reservation", "guided_check_in")
@retry_lost_race(turn=stay_property)
def log_checkin_requests(reservation: str, requests=None, note: str | None = None,
                         prices=None):
	"""Quick requests at check-in become service tickets (one each); a free
	note is kept on the step and, if given alone, raised as one ticket.
	`prices` ({request: amount}) bills a paid request (an extra bed, an
	airport drop) to the stay, by the hotel's tax rules and billing rules."""
	res = _res(reservation)
	_open(res)
	if isinstance(requests, str):
		requests = frappe.parse_json(requests) if requests.strip() else []
	requests = [r for r in (requests or []) if r in REQUEST_PRESETS]
	note = (note or "").strip()[:500]
	if isinstance(prices, str):
		prices = frappe.parse_json(prices) if prices.strip() else {}
	from kamra.api import create_ticket, post_stay_charge
	tickets = []
	# the step can be saved again (back, or a retry): a request already on
	# the bill is not charged twice. The row lock makes two saves at once
	# queue here, so the second reads the first one's `billed`.
	res.checkin_steps = frappe.db.get_value("Reservation", res.name, "checkin_steps",
	                                        for_update=True)
	billed = list((_records(res).get("guest_requests") or {}).get("billed") or [])
	# STAFF is checked above, but the night auditor has no folio or ticket
	# rights of its own: it posts as the governed agent, as housekeeping
	# charges do, and the step record below keeps who did it
	from kamra.authz import act_as
	from kamra.install import AGENT_EMAIL
	can_bill = frappe.has_permission("Folio", "bill")
	can_ticket = frappe.has_permission("Service Ticket", "create")
	as_agent = not (can_bill and can_ticket)
	with act_as(AGENT_EMAIL) if as_agent else nullcontext():
		for key in requests:
			subject, category, priority, charge_type = REQUEST_PRESETS[key]
			amount = flt((prices or {}).get(key))
			if charge_type and amount > 0 and key not in billed:
				post_stay_charge(res.name, charge_type, subject, amount,
				                 _request_tax_rate(res, charge_type))
				billed.append(key)
			tickets.append(create_ticket(
				res.property, f"{subject} ({res.guest_name})", category,
				priority=priority, room=res.room, reservation=res.name,
				guest=res.guest, description=note or None)["ticket"])
		if note and not requests:
			tickets.append(create_ticket(
				res.property, f"Request at check-in ({res.guest_name})", "Front Desk",
				room=res.room, reservation=res.name, guest=res.guest,
				description=note)["ticket"])
	record_step(res, "guest_requests", "done",
	            note=", ".join(REQUEST_PRESETS[k][0] for k in requests) or note or _("Nothing needed", lang=kept_lang()),
	            tickets=tickets, billed=billed)
	out = checkin_flow(reservation)
	out["tickets"] = tickets
	return out


@frappe.whitelist(methods=["POST"])
@require_perm("Reservation", "set_room_charges")
@retry_lost_race(turn=stay_property)
def set_room_charges(reservation: str, allowed: int = 1, reason: str | None = None):
	"""May the guest charge outlets, laundry and minibar to the room? POS,
	laundry and minibar postings check this flag. Changeable later in the
	stay by the desk or finance (logged)."""
	res = _res(reservation)
	if res.status not in ("Confirmed", "Checked In"):
		frappe.throw(_("Only a confirmed or in-house stay can change this."))
	allowed = 1 if cint(allowed) else 0
	frappe.db.set_value("Reservation", res.name, "room_charges_allowed", allowed,
	                    update_modified=False)
	res.room_charges_allowed = allowed
	record_step(res, "room_charges", "done",
	            note=(_("Room charges allowed", lang=kept_lang()) if allowed
	                  else _("Room charges blocked", lang=kept_lang()))
	            + (f": {reason.strip()}" if (reason or "").strip() else ""),
	            allowed=allowed)
	return checkin_flow(reservation)
