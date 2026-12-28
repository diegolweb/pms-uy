"""Changes to a booking that a connected assistant proposes, applied by Kamra.

The assistant (kamra.assistant_conversations) understands what the guest
wants; Kamra decides everything else. The assistant only proposes
(`propose_change`, scope `guest.changes`); it never picks the booking, prices
it, sees the holder's link or applies anything:

- The booking is the conversation's (link level 1): an OTA thread's own
  booking, or the one active booking whose guest's phone is exactly the
  WhatsApp number, in E.164. A number that only looks like it, a BSUID, or
  a number with several active bookings is level 0: nothing about bookings.
  With a booking reference typed by the guest the answer is always the same
  (`reference_checked`, no data): if the reference qualifies, the link goes
  to that booking's email only.
- Arrival time and a note (step 1) are applied when the reply carrying them
  goes out: `send` in Auto, or the desk's `send_draft`.
- New dates and cancellation (steps 2 and 3) are only for one-room bookings
  made on the hotel's website, without a voucher, hand-set price, package,
  negotiated rate or company. When the reply goes out Kamra hands the
  holder a one-time link (apps' `kamra_on_change_link` hook: the booking's
  confirmation email and, for dates, the WhatsApp of a level-1 number). The
  holder confirms on the hotel's page (kamra.public_api change_view /
  change_confirm / change_reject): 32 random bytes, only their SHA-256 kept,
  one use, 24 hours, void once the booking changes, confirmed only by POST,
  re-priced at the click.
- Money. Nights kept keep their booked rate, new nights take today's
  (keep_booked_nights). More to pay: a payment link for exactly the
  difference, and the dates change when it is paid (payments
  .settle_payment_link), once per payment; a room taken meanwhile leaves the
  request `failed` and a refund task. Less to pay, or a cancellation with a
  fee: a person (`approve_change`). A free cancellation Kamra applies and
  opens the refund task. Kamra never gives money back by itself.
- Every request keeps its trail (`events`), a snapshot of the booking before
  it is applied and an action-log row; the desk can undo dates, arrival and
  note (`undo_change`). A cancellation has no undo in Kamra.

Settings per property in Messaging Assistant Settings: changes_arrival,
changes_dates, changes_cancel (Off, Draft, Auto; the effective mode is the
lower of it and the platform's), change_min_days, change_link_whatsapp.
"""

from __future__ import annotations

import hashlib
import json
import secrets
from functools import partial

import frappe
from frappe import _
from frappe.utils import add_to_date, cint, date_diff, flt, get_datetime, getdate, now_datetime, nowdate

from kamra import assistant_conversations as ac
from kamra.authz import act_as, require_perm
from kamra.lost_race import property_of, retry_lost_race
from kamra.panel_language import kept_lang, kept_language
from kamra.stay_length import assert_stay_length

DT = "Assistant Change Request"
KINDS = ("arrival", "note", "dates", "cancel")
LINK_HOOK = "kamra_on_change_link"
APPLIED_HOOK = "kamra_on_change_applied"
EMAIL_HOOK = "kamra_holder_email"
MODE_FIELDS = {"arrival": "changes_arrival", "note": "changes_arrival", "dates": "changes_dates",
               "cancel": "changes_cancel"}
ORDER = ("off", "draft", "auto")
ACTIVE = ("Held", "Pending Payment", "Confirmed", "Checked In")
LINK_HOURS = 24
PAYMENT_HOURS = 2
LINKS_PER_DAY = 3
MAX_NOTE = 500
MIN_DAYS = 5
OPEN = ("proposed", "awaiting_holder", "awaiting_payment", "needs_staff")
REFERENCE_CHECKED = "reference_checked"


class ChangeConflict(frappe.ValidationError):
	"""The change can't go ahead as it stands (409)."""

	http_status_code = 409


class ChangeExpired(ac.AssistantConflict):
	"""The change a draft carries expired (24 hours) before the desk sent it
	(409): the text would promise a link that never goes."""


# ---------------------------------------------------------------------------
# Small pieces
# ---------------------------------------------------------------------------


def _hash(token: str) -> str:
	return hashlib.sha256(str(token).encode()).hexdigest()


def _json(value, default):
	if isinstance(value, (dict, list)):
		return value
	try:
		out = json.loads(value or "")
	except (TypeError, ValueError):
		return default
	return out if isinstance(out, type(default)) else default


def _event(doc, what: str, who: str) -> None:
	events = _json(doc.get("events"), [])
	events.append({"at": str(now_datetime().replace(microsecond=0)), "what": str(what)[:300], "who": who})
	doc.events = json.dumps(events, ensure_ascii=False)


def _who() -> str:
	return frappe.session.user or "Guest"


def _currency(property: str) -> str:
	from kamra.localization import default_currency, pack_for
	return frappe.get_cached_value("Property", property, "currency") or default_currency(pack_for(property))


def _money(property: str, amount) -> str:
	from kamra.localization import money_text
	return money_text(property, amount)


def _route(reservation: str | None) -> str | None:
	return f"/reservations?open={reservation}" if reservation else None


def _bell(property: str, subject, request: str, module: str = "front-desk", to_author: bool = False) -> None:
	"""`subject`: the line, or a function that returns it in the desk's language
	(the holder's page runs in the guest's)."""
	from kamra.notifications import record
	reservation = frappe.db.get_value(DT, request, "reservation") if request else None
	record(property, module, subject, doctype=DT, name=request, route=_route(reservation), to_author=to_author)


def _quiet(fn, *args):
	"""Run a Reservation check; True if it passed. Its message (which can
	name another booking) never reaches the caller's response."""
	log = list(getattr(frappe.local, "message_log", None) or [])
	muted = frappe.flags.mute_messages
	frappe.flags.mute_messages = True
	try:
		fn(*args)
		return True
	except frappe.ValidationError:
		return False
	finally:
		frappe.flags.mute_messages = muted
		frappe.local.message_log = log


# ---------------------------------------------------------------------------
# Settings and the link between a conversation and a booking
# ---------------------------------------------------------------------------


def _settings(property: str) -> frappe._dict:
	return frappe.db.get_value(ac.SETTINGS, {"property": property},
	                           ["enabled", "changes_arrival", "changes_dates", "changes_cancel",
	                            "change_min_days", "change_link_whatsapp"], as_dict=True) or frappe._dict()


def min_days(property: str) -> int:
	row = _settings(property)
	return MIN_DAYS if row.get("change_min_days") is None else max(0, cint(row.change_min_days))


def change_mode(property: str, provider: str | None, kind: str) -> str:
	"""off, draft or auto for this kind of change in a conversation of this
	platform: the lower of the platform's mode and the change's own. New
	dates and cancellation only on WhatsApp: an OTA's own booking changes on
	the platform."""
	platform = ac.mode_for(property, provider)
	if platform == "off" or kind not in MODE_FIELDS:
		return "off"
	if kind in ("dates", "cancel") and provider != "WhatsApp":
		return "off"
	own = ac.MODES.get(_settings(property).get(MODE_FIELDS[kind]) or "Off", "off")
	return min(platform, own, key=ORDER.index)


def link(facts) -> tuple[int, str | None, str | None]:
	"""(level, reservation, code): level 1 when the conversation is the
	booking's own - an OTA thread's booking, or WhatsApp from exactly (E.164)
	the phone of the guest of the one active booking here; else level 0 and
	not_linked or several_reservations."""
	if facts.channel == "ota":
		r = facts.get("reservation")
		row = frappe.db.get_value("Reservation", r, ["property", "status"], as_dict=True) if r else None
		if row and row.property == facts.property and row.status in ACTIVE:
			return 1, r, None
		return 0, None, "not_linked"
	number = str(facts.conversation or "")
	if not number.startswith("+"):
		return 0, None, "not_linked"  # a BSUID: no number to match
	guests = frappe.get_all("Guest", filters={"phone": number}, pluck="name")
	if not guests:
		return 0, None, "not_linked"
	rows = frappe.get_all("Reservation", filters={
		"property": facts.property, "guest": ("in", guests), "status": ("in", ACTIVE)},
		# a guest still in house past their departure date has a stay now
		or_filters=[["status", "=", "Checked In"], ["check_out_date", ">=", nowdate()]],
		pluck="name", limit=2)
	if len(rows) == 1:
		return 1, rows[0], None
	return 0, None, ("several_reservations" if rows else "not_linked")


def conversation_changes(property: str, facts) -> dict:
	"""For assistant_conversations.context: each change's effective mode and
	the conversation's link level."""
	level, _r, _c = link(facts)
	return {"arrival": change_mode(property, facts.provider, "arrival"),
	        "dates": change_mode(property, facts.provider, "dates"),
	        "cancel": change_mode(property, facts.provider, "cancel"),
	        "link_level": level}


def holder_email(reservation: str) -> str | None:
	"""Where the booking's confirmation went: the guest's email, only if the
	booking's confirmation went to it. None: no self-service. For the app
	that sends the link (kamra_on_change_link).

	The app that sends the confirmation keeps, for good, where it went: its
	`kamra_holder_email` hook, (reservation, email) -> True if the
	booking's confirmation went to that address. Without it, a mail about
	this booking still in Frappe's mail queue - which Frappe clears after
	30 days."""
	from kamra.guest_email import of_booking
	email = of_booking(frappe.get_doc("Reservation", reservation)).lower() \
		if frappe.db.exists("Reservation", reservation) else ""
	if not email:
		return None
	for path in ac._hook_paths(EMAIL_HOOK):
		try:
			if frappe.get_attr(path)(reservation, email):
				return email
		except Exception as e:
			# the type only: a message could carry the address
			frappe.log_error(title=f"{EMAIL_HOOK} failed: {path}"[:140], message=type(e).__name__,
			                 reference_doctype="Reservation", reference_name=reservation)
	queues = frappe.get_all("Email Queue", filters={"reference_doctype": "Reservation",
	                                                "reference_name": reservation}, pluck="name", limit=50)
	sent_to = frappe.get_all("Email Queue Recipient", filters={"parent": ("in", queues)},
	                         pluck="recipient") if queues else []
	return email if email in {str(r or "").strip().lower() for r in sent_to} else None


def _page_configured() -> bool:
	return bool(str(frappe.conf.get("kamra_change_page_url") or "").strip())


def page_url(token: str, lang: str = "") -> str | None:
	"""The holder's page: site config kamra_change_page_url (with {lang}
	for es, pt or en), the token after #t= so it never reaches a server log."""
	template = str(frappe.conf.get("kamra_change_page_url") or "").strip()
	if not template:
		return None
	lang = lang if lang in ("es", "pt", "en") else "es"
	return template.replace("{lang}", lang) + "#t=" + token


# ---------------------------------------------------------------------------
# What a change would do (Kamra's rules; the assistant decides none of it)
# ---------------------------------------------------------------------------


def _web_refusal(res, check_in=None, check_out=None) -> str | None:
	"""Steps 2 and 3 are for the hotel's own one-room web bookings at the
	price the engine sets."""
	if res.source == "OTA" or res.get("channel") or res.get("ota_ref"):
		return "ota"
	if res.source != "Website":
		return "not_web"
	hand = any(flt(n.get("hand_price")) > 0 for n in res.get("night_rates") or [])
	if (res.get("voucher") or not cint(res.get("auto_price")) or hand or flt(res.get("agreed_rate"))
			or res.get("itinerary") or res.get("group_booking") or res.get("company")):
		return "special_price"
	if res.get("rate_plan") and frappe.db.get_value("Rate Plan", res.rate_plan, "modifier_type") \
			not in (None, "", "Percent"):
		return "special_price"
	from kamra.pricing import active_holiday_package
	for ci, co in ((res.check_in_date, res.check_out_date), (check_in, check_out)):
		if ci and co and active_holiday_package(res.property, ci, co, res.room_type):
			return "special_price"
	return None


def _stay_money(res) -> dict:
	return {"check_in": str(res.check_in_date), "check_out": str(res.check_out_date),
	        "nights": date_diff(res.check_out_date, res.check_in_date),
	        "total": round(flt(res.amount_after_tax), 2)}


def _must_leave_room(reservation: str, check_in: str, check_out: str) -> bool:
	"""Whether a stay still to arrive takes the new dates without its room
	number: that room is booked or blocked on them, but the type has a room
	left every night, as the booking page counts (stays_left)."""
	res = frappe.get_doc("Reservation", reservation)
	if res.status != "Confirmed" or not res.room:
		return False
	res.check_in_date, res.check_out_date = check_in, check_out
	if _quiet(res.validate_no_overlap) and not frappe.db.exists("Room Block", {
			"room": res.room, "block_status": "Active",
			"from_date": ("<", check_out), "to_date": (">", check_in)}):
		return False
	from kamra.siu.availability import stays_left
	return stays_left(res.property, res.room_type, check_in, check_out, exclude=reservation) > 0


def _dates_preview(reservation: str, check_in: str, check_out: str, window: int) -> tuple[str | None, dict | None]:
	"""(code, preview) of new dates: priced as the save will price them
	(nights kept at their booked rate, new nights at today's quote), and the
	rooms checked as the save checks them. Nothing is written."""
	res = frappe.get_doc("Reservation", reservation)
	code = _web_refusal(res, check_in, check_out)
	if code:
		return code, None
	from kamra import sold_terms
	# a non-refundable booking keeps its dates (D-HR-178): new dates or more
	# nights are for the hotel to give, as an exception
	if sold_terms.of(res)["non_refundable"]:
		return "non_refundable", None
	if (str(res.check_in_date), str(res.check_out_date)) == (check_in, check_out):
		return "same_dates", None
	today = getdate(nowdate())
	if res.status == "Checked In":
		# during the stay: only more nights at the end
		if check_in != str(res.check_in_date) or getdate(check_out) <= getdate(res.check_out_date):
			return "inside_window", None
	elif res.status != "Confirmed":
		return "status", None
	elif date_diff(res.check_in_date, today) < window or date_diff(check_in, today) < window:
		return "inside_window", None
	if not _quiet(assert_stay_length, check_in, check_out):
		return "unavailable", None
	current = _stay_money(res)
	before = frappe.get_doc("Reservation", reservation)
	res.flags.keep_booked_nights = True
	from kamra.api import _reprice_preview
	pv = _reprice_preview(res, check_in_date=check_in, check_out_date=check_out)
	res._doc_before_save = before
	res.flags.guest_asks_dates = True  # the minimum holds for the guest, also on a stay the desk agreed below it
	if _must_leave_room(reservation, check_in, check_out):
		res.room = None
	for check in (res.validate_dates, res.validate_minimum_nights, res.validate_no_overlap,
	              res.validate_type_capacity, res.validate_villa_lockout):
		if not _quiet(check):
			return "unavailable", None
	new_total = round(flt(pv["new_amount"]), 2)
	difference = round(new_total - current["total"], 2)
	return None, {
		"current": current,
		"new": {"check_in": check_in, "check_out": check_out,
		        "nights": date_diff(check_out, check_in), "total": new_total},
		"difference": difference, "currency": _currency(res.property),
		"money": "pay" if difference > 0.005 else "refund" if difference < -0.005 else "none",
		"fee": 0.0, "refund": dates_refund(difference, flt(res.advance_paid), new_total),
		"free_until": str(frappe.utils.add_days(res.check_in_date, -window)) if res.status == "Confirmed" else None,
	}


def dates_refund(difference: float, paid: float, new_total: float) -> float:
	"""What really goes back to the holder on new dates: never more than the
	total goes down, nor than what was paid beyond the new total (with only
	a deposit paid, often nothing)."""
	if difference > -0.005:
		return 0.0
	return round(min(-difference, max(0.0, paid - new_total)), 2)


def _cancel_preview(reservation: str) -> tuple[str | None, dict | None]:
	"""(code, preview) of cancelling now, by the hotel's policy: `new` is
	null, `fee` what the policy charges, `refund` what really goes back
	(what was paid less the fee; nothing if nothing was paid) and
	`difference` the fee less the stay's total."""
	res = frappe.get_doc("Reservation", reservation)
	code = _web_refusal(res)
	if code:
		return code, None
	if res.status not in ("Confirmed", "Pending Payment", "Held"):
		return "status", None
	from kamra.api import UNSECURED_STATUSES, _cancellation_terms
	unsecured = res.status in UNSECURED_STATUSES
	terms = None if unsecured else _cancellation_terms(res)
	fee = 0.0 if unsecured else round(flt(terms["estimated_fee"]), 2)
	current = _stay_money(res)
	back = round(max(0.0, flt(res.advance_paid) - fee), 2)
	free_until = None
	if terms and not terms.get("tier") and not terms.get("non_refundable_season"):
		free_until = str(frappe.utils.add_days(res.check_in_date, -cint(terms["free_cancel_days"])))
	return None, {
		"current": current,
		"new": None,
		"difference": round(fee - current["total"], 2), "currency": _currency(res.property),
		"money": "refund" if back > 0.005 else "none", "fee": fee, "refund": back, "free_until": free_until,
	}


def seen_total(preview: dict) -> float:
	"""The total the holder is shown and sends back to confirm: the new
	stay's, or for a cancellation (no new stay) the current one."""
	return flt((preview.get("new") or preview.get("current") or {}).get("total"))


def _price_moved(old: dict, new: dict) -> bool:
	"""The total, the fee or what goes back is not what was shown."""
	return (abs(seen_total(old) - seen_total(new)) >= 0.01 or abs(flt(old.get("fee")) - flt(new.get("fee"))) >= 0.01
	        or ("refund" in old and abs(flt(old.get("refund")) - flt(new.get("refund"))) >= 0.01))


def _payload(kind: str, payload) -> dict:
	"""The change's own data, checked; anything malformed is a 417."""
	data = _json(payload, {})
	if kind == "arrival":
		eta = str(data.get("eta") or "").strip()
		parts = eta.split(":")
		if len(parts) != 2 or not all(p.isdigit() and len(p) == 2 for p in parts) \
				or int(parts[0]) > 23 or int(parts[1]) > 59:
			frappe.throw(_("The arrival time must be HH:MM."))
		return {"eta": eta}
	if kind == "note":
		text = " ".join(str(data.get("text") or "").split())
		if not text or len(text) > MAX_NOTE:
			frappe.throw(_("A note has 1 to {0} characters.").format(MAX_NOTE))
		return {"text": text}
	if kind == "dates":
		out = {}
		for key in ("check_in", "check_out"):
			value = str(data.get(key) or "").strip()
			try:
				if len(value) != 10 or str(getdate(value)) != value:
					raise ValueError
			except Exception:
				frappe.throw(_("Dates must be YYYY-MM-DD."))
			out[key] = value
		if out["check_out"] <= out["check_in"]:
			frappe.throw(_("Check-out must be after check-in."))
		return out
	return {}


def _evaluate(property: str, facts, kind: str, payload: dict, reservation: str | None,
              level: int, link_code: str | None) -> tuple[str | None, dict | None]:
	"""(code, preview) of a proposed change, by Kamra's rules, in the order
	the codes are documented."""
	if change_mode(property, facts.provider, kind) == "off":
		return "mode_off", None
	if not reservation:
		return link_code or "not_linked", None
	res = frappe.db.get_value("Reservation", reservation, ["status", "property"], as_dict=True)
	if not res or res.property != property:
		return "not_linked", None
	if kind in ("arrival", "note"):
		if level < 1:
			return "not_linked", None
		allowed = ("Confirmed",) if kind == "arrival" else ("Confirmed", "Checked In", "Held", "Pending Payment")
		return (None, None) if res.status in allowed else ("status", None)
	if kind == "dates":
		code, preview = _dates_preview(reservation, payload["check_in"], payload["check_out"], min_days(property))
	else:
		code, preview = _cancel_preview(reservation)
	if code:
		return code, None
	if not holder_email(reservation):
		return "no_confirmation_email", None
	if not _page_configured():
		return "mode_off", None  # no page to confirm on
	if kind == "dates" and preview["money"] == "pay":
		from kamra.public_api import _online_payment
		if not _online_payment(property):
			return "mode_off", None  # no gateway to charge the difference
	since = add_to_date(now_datetime(), hours=-24)
	for field, value in (("reservation", reservation), ("conversation", facts.conversation)):
		sent = frappe.db.count(DT, {"property": property, field: value, "kind": ("in", ("dates", "cancel")),
		                            "token_hash": ("is", "set"), "creation": (">=", since)})
		if sent >= LINKS_PER_DAY:
			return "limit", None
	return None, preview


# ---------------------------------------------------------------------------
# The contract: what the connected assistant calls (scope guest.changes)
# ---------------------------------------------------------------------------


@frappe.whitelist(methods=["POST"])
@require_perm(ac.DT, "assistant_api")
def propose_change(property: str, channel: str, conversation: str, kind: str, payload=None,
                   reference: str = "", turn: str = "") -> dict:
	"""Propose a change to the conversation's booking: {request, state, code,
	preview}. Kamra picks the booking and decides; nothing changes until the
	reply carrying the request goes out (suggest/send with change_request)
	and, for dates and cancellation, the holder confirms. `refused` comes
	with its code. With a booking reference the answer is always proposed,
	reference_checked and no preview: whether it exists is never said. Never
	an email, a phone, a token or a link; 403 another's conversation."""
	if kind not in KINDS:
		frappe.throw(_("Unknown change: {0}").format(str(kind)[:40]))
	data = _payload(kind, payload)
	facts = ac._conversation(property, channel, conversation)
	reference = str(reference or "").strip()[:140]
	doc = frappe.get_doc({"doctype": DT, "property": property, "channel": facts.channel,
	                      "conversation": facts.conversation, "kind": kind,
	                      "payload": json.dumps(data, ensure_ascii=False), "turn": str(turn or "")[:140],
	                      "events": "[]"})
	if reference:
		# level 0: only a booking of this property by its reference, and only
		# to its email; the answer is the same whatever happened
		row = frappe.db.get_value("Reservation", reference, ["name", "property"], as_dict=True)
		target = row.name if row and row.property == property else None
		code, preview = _evaluate(property, facts, kind, data, target, 0, "not_linked")
		doc.update({"reservation": target, "reference": reference, "link_level": 0,
		            "state": "rejected" if code else "proposed", "code": code or None,
		            "preview": json.dumps(preview) if preview else None})
		_event(doc, f"proposed with a reference: {code or 'qualifies'}", "assistant")
		doc.insert(ignore_permissions=True)
		return {"request": doc.name, "state": "proposed", "code": REFERENCE_CHECKED, "preview": None}
	level, reservation, link_code = link(facts)
	code, preview = _evaluate(property, facts, kind, data, reservation, level, link_code)
	if code:
		return {"request": None, "state": "refused", "code": code, "preview": None}
	doc.update({"reservation": reservation, "link_level": level, "state": "proposed",
	            "preview": json.dumps(preview) if preview else None})
	_event(doc, "proposed", "assistant")
	doc.insert(ignore_permissions=True)
	return {"request": doc.name, "state": "proposed", "code": None, "preview": preview}


# ---------------------------------------------------------------------------
# Attached to a reply: run when it goes out (assistant_conversations)
# ---------------------------------------------------------------------------


def _attached(property: str, facts, request: str, *, lock: bool = True):
	"""The request, if it is this conversation's and still open to attach."""
	row = frappe.db.get_value(DT, str(request or ""), "*", as_dict=True, for_update=lock)
	if not row or row.property != property or row.channel != facts.channel \
			or row.conversation != facts.conversation:
		frappe.throw(_("Change request not found."), frappe.PermissionError)
	ran = any(e.get("what") == "reply sent" for e in _json(row.events, []) if isinstance(e, dict))
	if row.state != "proposed" and not (row.reference and row.state == "rejected" and not ran):
		ac._conflict(_("That change request is no longer open."))
	return row


def attach(property: str, facts, request: str, draft_id: str) -> None:
	"""suggest: the draft carries the request; a request the previous draft
	carried is rejected (the draft it rode on is gone)."""
	row = _attached(property, facts, request)
	if change_mode(property, facts.provider, row.kind) == "off":
		ac._conflict(_("Changes of this kind are off for this conversation."))
	for old in frappe.get_all(DT, filters={"property": property, "channel": facts.channel,
	                                       "conversation": facts.conversation, "state": "proposed",
	                                       "draft_id": ("is", "set"), "name": ("!=", row.name)}, pluck="name"):
		reject(old, "the draft it was attached to was replaced", "assistant")
	frappe.db.set_value(DT, row.name, "draft_id", draft_id, update_modified=False)


def drafted(property: str, facts, draft_id: str) -> str | None:
	"""The request the current draft carries, if any (an expired one too:
	see `still_open`)."""
	if not draft_id:
		return None
	return frappe.db.get_value(DT, {"property": property, "channel": facts.channel,
	                                "conversation": facts.conversation, "draft_id": draft_id,
	                                "state": ("in", ("proposed", "rejected", "expired"))}, "name")


def still_open(request: str) -> None:
	"""send_draft, before running the draft's change: a request that expired
	(or is past its 24 hours and the clock has not got to it yet) is a 409
	ChangeExpired and nothing goes out; the request is left `expired` (the
	tray reads it again after the 409). The desk sends the draft without
	the change (drop_change) or asks the assistant again."""
	row = frappe.db.get_value(DT, request, ["state", "creation"], as_dict=True)
	if not row:
		return
	late = row.state == "proposed" and get_datetime(row.creation) <= add_to_date(now_datetime(), hours=-LINK_HOURS)
	if late:
		doc = frappe.get_doc(DT, request)
		doc.state = "expired"
		_event(doc, "expired (proposed) when the desk sent its draft", frappe.session.user)
		doc.save(ignore_permissions=True)
		# keep it expired: nothing else was written in this call, and the 409 below rolls back the rest
		frappe.db.commit()  # nosemgrep: frappe-manual-commit -- the expiry the tray reads after the 409
	if late or row.state == "expired":
		frappe.throw(_("The change this draft carries expired after {0} hours: send the draft without it or "
		               "ask the assistant again.").format(LINK_HOURS), ChangeExpired)


def reject(request: str, why: str, who: str) -> None:
	doc = frappe.get_doc(DT, request)
	if doc.state not in ("proposed", "awaiting_holder"):
		return
	doc.state = "rejected"
	_event(doc, f"rejected: {why}", who)
	doc.save(ignore_permissions=True)


def execute(property: str, facts, request: str, *, by: str, auto: bool) -> dict:
	"""Run a request as its reply goes out: arrival and note are applied;
	dates and cancellation get the holder's link. Re-checked now: a request
	that no longer holds (another booking, its price moved, the rooms gone)
	is a 409 and nothing is sent. {state[, code]} for the caller; a
	reference's request always answers proposed / reference_checked."""
	row = _attached(property, facts, request)
	mode = change_mode(property, facts.provider, row.kind)
	if mode == "off" or (auto and mode != "auto"):
		ac._conflict(_("This change needs the desk: send it as a draft."))
	doc = frappe.get_doc(DT, row.name)
	data = _json(doc.payload, {})
	if doc.reference:
		if doc.state == "proposed":
			code, preview = _evaluate(property, facts, doc.kind, data, doc.reservation, 0, "not_linked")
			if code:
				doc.update({"state": "rejected", "code": code})
				_event(doc, f"refused when sent: {code}", by)
			else:
				doc.preview = json.dumps(preview)
				_send_link(doc, facts, by, whatsapp=False)
		_event(doc, "reply sent", by)
		doc.save(ignore_permissions=True)
		_bell(property, lambda: _("A guest gave booking reference {0}: {1}").format(
			doc.reference, _reference_result(doc)), doc.name)
		return {"state": "proposed", "code": REFERENCE_CHECKED}
	level, reservation, link_code = link(facts)
	if reservation != doc.reservation:
		ac._conflict(_("The conversation is no longer linked to that booking."))
	code, preview = _evaluate(property, facts, doc.kind, data, reservation, level, link_code)
	if code:
		ac._conflict(_("The change can't go ahead now: {0}").format(code))
	if doc.kind in ("arrival", "note"):
		_apply_step1(doc, data, by)
		return {"state": "applied"}
	if _price_moved(_json(doc.preview, {}), preview):
		ac._conflict(_("The price changed since it was proposed: propose it again."))
	doc.preview = json.dumps(preview)
	whatsapp = bool(doc.kind == "dates" and facts.channel == "whatsapp" and level == 1
	                and cint(_settings(property).get("change_link_whatsapp", 1)))
	_send_link(doc, facts, by, whatsapp=whatsapp)
	return {"state": "awaiting_holder"}


def _reference_result(doc) -> str:
	if doc.state == "awaiting_holder":
		return _("the link went to the booking's email")
	return _("nothing was sent ({0})").format(doc.code or "-")


def _send_link(doc, facts, by: str, *, whatsapp: bool) -> None:
	"""Mint the holder's one-time link and hand it to the apps after the commit."""
	token = secrets.token_urlsafe(32)
	doc.update({"state": "awaiting_holder", "token_hash": _hash(token),
	            "expires_at": add_to_date(now_datetime(), hours=LINK_HOURS),
	            "reservation_version": str(frappe.db.get_value("Reservation", doc.reservation, "modified"))})
	_event(doc, "link sent to the holder" + (" (email and WhatsApp)" if whatsapp else " (email)"), by)
	doc.save(ignore_permissions=True)
	body = {"property": doc.property, "request": doc.name, "reservation": doc.reservation, "kind": doc.kind,
	        "url": page_url(token), "channel": facts.channel, "conversation": facts.conversation,
	        "whatsapp": whatsapp}
	ac._after_commit(partial(ac._run_hooks, body, LINK_HOOK))


# ---------------------------------------------------------------------------
# Applying
# ---------------------------------------------------------------------------


def _snapshot(res) -> dict:
	return {
		"check_in": str(res.check_in_date), "check_out": str(res.check_out_date), "status": res.status,
		"night_rates": [{k: (str(n.get(k)) if k == "stay_date" else n.get(k)) for k in (
			"stay_date", "rate", "gst_rate", "meal_amount", "demand_premium_pct", "hand_price")}
			for n in res.get("night_rates") or []],
		"amount_before_tax": flt(res.amount_before_tax), "tax_amount": flt(res.tax_amount),
		"amount_after_tax": flt(res.amount_after_tax), "discount_amount": flt(res.get("discount_amount")),
		"eta": res.get("eta"), "late_arrival": cint(res.get("late_arrival")),
		"special_requests": res.get("special_requests"), "room": res.get("room"),
	}


def _log(doc, rationale: str) -> None:
	from kamra.savings import log_action
	log_action("assistant_change", "Reservation", doc.reservation, doc.property,
	           rationale=f"{doc.name}: {rationale}", agent_name="Assistant", channel="API")


def _applied(doc, by: str, what: str) -> None:
	doc.update({"state": "applied", "applied_at": now_datetime(), "applied_by": by})
	_event(doc, f"applied: {what}", by)
	doc.save(ignore_permissions=True)
	_bell(doc.property, lambda: _("Change applied by the assistant on {0}: {1}").format(doc.reservation, what), doc.name)
	body = {"property": doc.property, "request": doc.name, "reservation": doc.reservation, "kind": doc.kind}
	ac._after_commit(partial(ac._run_hooks, body, APPLIED_HOOK))


def _apply_step1(doc, data: dict, by: str) -> None:
	res = frappe.get_doc("Reservation", doc.reservation)
	doc.snapshot = json.dumps(_snapshot(res), default=str)
	if doc.kind == "arrival":
		values, what = {"eta": data["eta"]}, f"ETA {data['eta']}"
	else:
		line = f"[IA {now_datetime():%d-%m}] {data['text']}"
		values = {"special_requests": f"{res.special_requests}\n{line}" if res.special_requests else line}
		what = _("note added", lang=kept_lang())
	frappe.db.set_value("Reservation", res.name, values)
	_log(doc, what)
	_applied(doc, by, what)


def _apply_dates(doc, by: str) -> str | None:
	"""Move the booking to the request's dates at the confirmed price; the
	reason when it can't (nothing written then)."""
	data = _json(doc.payload, {})
	confirmed = flt((_json(doc.preview, {}).get("new") or {}).get("total"))
	# the window was checked when the holder confirmed; a payment that lands
	# after midnight does not undo that
	code, preview = _dates_preview(doc.reservation, data["check_in"], data["check_out"], 0)
	if code:
		return code
	if abs(flt(preview["new"]["total"]) - confirmed) >= 0.01:
		return "price_changed"
	res = frappe.get_doc("Reservation", doc.reservation)
	snapshot = _snapshot(res)
	res.flags.keep_booked_nights = True
	res.flags.ignore_permissions = True
	frappe.db.savepoint("assistant_change")
	from kamra.api import _amend_dates
	note = doc.name
	if _must_leave_room(res.name, data["check_in"], data["check_out"]):
		note += f"; room {res.room} is taken on the new dates, assign another"
		res.room = None
	try:
		_amend_dates(res, data["check_in"], data["check_out"], confirm_price=1, note=note)
	except frappe.ValidationError:
		frappe.db.rollback(save_point="assistant_change")
		frappe.local.message_log = []
		return "unavailable"
	doc.snapshot = json.dumps(snapshot, default=str)
	return None


def _cancel(doc, by: str, waive_fee: int = 0) -> float:
	from kamra.api import UNSECURED_STATUSES, _do_cancel
	res = frappe.get_doc("Reservation", doc.reservation)
	doc.snapshot = json.dumps(_snapshot(res), default=str)
	# told by its own bell and its own mail (_applied): not twice
	res.flags.kamra_assistant_change = doc.name
	out = _do_cancel(res, reason="Guest request", note=doc.name, waive_fee=waive_fee,
	                 no_fee=res.status in UNSECURED_STATUSES)
	return flt(out.get("fee"))


def _refund_task(doc, amount: float, why: str) -> None:
	"""A person gives money back: a task for the desk and the bell of whoever
	refunds. Kamra never does it by itself."""
	if amount <= 0.005:
		return
	gateway = frappe.db.get_value("Payment Gateway Settings", {"property": doc.property, "enabled": 1},
	                              "gateway") or _(
		"the payment link", lang=kept_lang())
	from kamra.notifications import in_desk_language
	subject = in_desk_language(doc.property, lambda: _("Refund {0} by {1}: {2}").format(
		_money(doc.property, amount), gateway, doc.reservation))
	ticket = frappe.get_doc({"doctype": "Service Ticket", "property": doc.property, "subject": subject[:140],
	                         "description": f"{doc.name}: {why}", "category": "Front Desk", "priority": "Urgent",
	                         "reservation": doc.reservation, "source": "AI Agent"})
	ticket.flags.kamra_told = True  # the bell below says the same
	ticket.insert(ignore_permissions=True)
	_bell(doc.property, subject, doc.name, module="finance", to_author=True)
	_event(doc, f"refund task: {amount:.2f} ({why})", "system")


def _fail(doc, code: str, why: str, refund: float = 0.0) -> None:
	doc.update({"state": "failed", "code": code})
	_event(doc, f"failed: {why}", "system")
	_refund_task(doc, refund, why)
	doc.save(ignore_permissions=True)
	_bell(doc.property, lambda: _("A change the guest confirmed could not be applied on {0}: {1}").format(
		doc.reservation, code), doc.name)


# ---------------------------------------------------------------------------
# The holder (kamra.public_api: change_view, change_confirm, change_reject)
# ---------------------------------------------------------------------------


def by_token(token: str, *, lock: bool = False) -> tuple[object | None, str | None]:
	"""(request, error code): invalid, used, expired or stale."""
	token = str(token or "").strip()
	if not 20 <= len(token) <= 128:
		return None, "invalid"
	name = frappe.db.get_value(DT, {"token_hash": _hash(token)}, "name", for_update=lock)
	if not name:
		return None, "invalid"
	doc = frappe.get_doc(DT, name)
	if doc.state == "expired" or (doc.state == "awaiting_holder" and doc.expires_at
	                              and get_datetime(doc.expires_at) <= now_datetime()):
		return doc, "expired"
	if doc.state != "awaiting_holder":
		return doc, "used"
	if str(frappe.db.get_value("Reservation", doc.reservation, "modified")) != str(doc.reservation_version):
		return doc, "stale"
	return doc, None


def _terms(doc) -> str:
	if doc.kind == "dates":
		from kamra import sold_terms
		if doc.reservation and sold_terms.of(frappe.get_doc("Reservation", doc.reservation))["non_refundable"]:
			return _("This booking is non-refundable: if you cancel, 100% of the stay is charged and there is no refund.")
		return _("New dates up to {0} days before arrival, if there are rooms. The nights you keep keep "
		         "their price and new nights are at today's price. If the total goes up you pay the "
		         "difference before the change; if it goes down, the hotel refunds the difference.").format(
			min_days(doc.property))
	res = frappe.get_doc("Reservation", doc.reservation)
	if res.status in ("Pending Payment", "Held"):
		return _("This booking is not paid yet: cancelling it is free.")
	from kamra import sold_terms
	sold = sold_terms.of(res)
	if sold["non_refundable"]:
		return _("This booking is non-refundable: if you cancel, 100% of the stay is charged and there is no refund.")
	days = sold["free_cancel_days"]
	return _("Free cancellation up to {0} days before arrival; after that the hotel's cancellation fee "
	         "applies. Refunds go back by the same means of payment.").format(days)


def view(doc) -> dict:
	preview = _json(doc.preview, {})
	res = frappe.db.get_value("Reservation", doc.reservation, ["guest"], as_dict=True)
	from kamra.public_api import _zoned
	return {
		"kind": doc.kind, "reference": doc.reservation,
		"first_name": frappe.db.get_value("Guest", res.guest, "first_name") if res and res.guest else None,
		"current": preview.get("current"), "new": preview.get("new"),
		"difference": preview.get("difference"), "fee": preview.get("fee"), "refund": preview.get("refund"),
		"currency": preview.get("currency"), "terms": _terms(doc), "state": doc.state, "expires_on": _zoned(doc.expires_at),
	}


def confirm(doc, shown_total, return_url: str | None = None) -> dict:
	"""The holder pressed Confirm (POST). Re-priced now; a total other than
	the one they saw is shown again (price_changed) and nothing happens."""
	data = _json(doc.payload, {})
	if doc.kind == "dates":
		code, preview = _dates_preview(doc.reservation, data["check_in"], data["check_out"], min_days(doc.property))
	else:
		code, preview = _cancel_preview(doc.reservation)
	if code:
		doc.update({"state": "failed", "code": code})
		_event(doc, f"failed at the holder's confirmation: {code}", "holder")
		doc.save(ignore_permissions=True)
		_bell(doc.property, lambda: _("A change the guest confirmed could not be applied on {0}: {1}").format(
			doc.reservation, code), doc.name)
		return {"error": "unavailable" if code == "unavailable" else "stale"}
	try:
		seen = round(float(shown_total), 2)
	except (TypeError, ValueError):
		seen = None
	# what the holder saw is the stored preview: a total or a fee that moved
	# since is shown again
	if seen is None or abs(seen - seen_total(preview)) >= 0.01 or _price_moved(_json(doc.preview, {}), preview):
		doc.preview = json.dumps(preview)
		_event(doc, "price changed before the holder confirmed", "holder")
		doc.save(ignore_permissions=True)
		return {"state": "awaiting_holder", "code": "price_changed", "preview": preview}
	doc.update({"preview": json.dumps(preview), "link_level": 2})
	_event(doc, "confirmed by the holder", "holder")
	if doc.kind == "cancel":
		if flt(preview["fee"]) > 0.005:
			doc.update({"state": "needs_staff", "refund_due": flt(preview["refund"])})
			_event(doc, "a cancellation with a fee: a person decides", "system")
			doc.save(ignore_permissions=True)
			_bell(doc.property, lambda: _("Cancellation with a fee to decide on {0}").format(doc.reservation), doc.name)
			return {"state": "needs_staff"}
		doc.refund_due = flt(preview["refund"])  # all that was paid: no fee
		_cancel(doc, "holder")
		_log(doc, "cancelled free of charge")
		_refund_task(doc, flt(doc.refund_due), _("cancelled free of charge"))
		from kamra.notifications import in_desk_language
		_applied(doc, "holder", in_desk_language(doc.property, lambda: _("cancelled free of charge")))
		return {"state": "applied"}
	difference = flt(preview["difference"])
	if difference < -0.005:
		doc.update({"state": "needs_staff", "refund_due": flt(preview["refund"])})
		_event(doc, "the total goes down: a person applies it and refunds", "system")
		doc.save(ignore_permissions=True)
		_bell(doc.property, lambda: _("New dates with a refund to approve on {0}").format(doc.reservation), doc.name)
		return {"state": "needs_staff"}
	if difference > 0.005:
		return _ask_payment(doc, difference, return_url)
	code = _apply_dates(doc, "holder")
	if code:
		_fail(doc, code, code)
		return {"error": "unavailable"}
	_applied(doc, "holder", f"{data['check_in']} → {data['check_out']}")
	return {"state": "applied"}


def _ask_payment(doc, amount: float, return_url: str | None) -> dict:
	"""Charge first, apply when paid: a link for exactly the difference on
	the guest folio that expires with the request (PAYMENT_HOURS), on
	gateways that take an expiry; a payment that still lands later goes to
	a refund task (on_link_paid)."""
	from kamra import payments
	from kamra.folio import open_folio
	from kamra.public_api import GUEST_AGENT, _zoned
	expires = add_to_date(now_datetime(), hours=PAYMENT_HOURS)
	with act_as(GUEST_AGENT):
		folio = open_folio(frappe.get_doc("Reservation", doc.reservation))
		out = payments.create_payment_link(folio, amount=round(amount, 2), purpose=payments.STAY_CHANGE,
		                                   return_url=return_url, expires_at=expires)
	doc.update({"state": "awaiting_payment", "payment_link_id": out["link_id"], "amount_due": round(amount, 2),
	            "expires_at": expires})
	_event(doc, f"payment link for {amount:.2f}", "system")
	doc.save(ignore_permissions=True)
	return {"state": "awaiting_payment", "payment_url": out["url"], "payment_expires_on": _zoned(doc.expires_at)}


def holder_rejects(doc) -> dict:
	"""«It wasn't me»: the request goes and the desk's bell rings."""
	doc.state = "rejected"
	_event(doc, "the holder says it was not them", "holder")
	doc.save(ignore_permissions=True)
	_bell(doc.property, lambda: _("The guest says they did not ask for a change on {0}").format(doc.reservation), doc.name)
	return {"state": "rejected"}


# ---------------------------------------------------------------------------
# The payment (payments.settle_payment_link) and the clock
# ---------------------------------------------------------------------------


def on_link_paid(folio: str, link_id: str, amount: float) -> None:
	"""A payment posted on a link: if it is a request's, apply it - once.
	Paid late, twice or short, or the rooms gone: failed and a refund task.
	Never lets the payment itself fail."""
	name = frappe.db.get_value(DT, {"payment_link_id": str(link_id or "")}, "name", for_update=True)
	if not name:
		return
	frappe.db.savepoint("assistant_change_paid")
	try:
		doc = frappe.get_doc(DT, name)
		if doc.state != "awaiting_payment":
			_event(doc, f"paid {flt(amount):.2f} while {doc.state}", "system")
			_refund_task(doc, flt(amount), _("paid when the change was no longer waiting for it"))
			doc.save(ignore_permissions=True)
			return
		_event(doc, f"paid {flt(amount):.2f}", "system")
		if flt(amount) + 0.005 < flt(doc.amount_due):
			_fail(doc, "short_payment", "paid less than the difference", refund=flt(amount))
			return
		code = _apply_dates(doc, "holder")
		if code:
			_fail(doc, code, "the change could not be applied once paid", refund=flt(amount))
			return
		data = _json(doc.payload, {})
		_applied(doc, "holder", f"{data['check_in']} → {data['check_out']}")
	except Exception:
		frappe.db.rollback(save_point="assistant_change_paid")
		frappe.log_error(title=f"Assistant change {name}: payment not applied",
		                 message=frappe.get_traceback(with_context=False))
		doc = frappe.get_doc(DT, name)
		if doc.state == "awaiting_payment":
			_fail(doc, "error", "an error applying it once paid", refund=flt(amount))


def on_link_annulled(link_id: str, state: str = "Annulled") -> None:
	"""A request's payment link the desk annulled (or a newer link replaced,
	kamra.payments.annul_link): the request waiting for it expires, as if its
	time had run out. The booking is never touched."""
	name = frappe.db.get_value(DT, {"payment_link_id": str(link_id or ""), "state": "awaiting_payment"}, "name")
	if not name:
		return
	doc = frappe.get_doc(DT, name)
	doc.state = "expired"
	_event(doc, "payment link annulled by the desk" if state == "Annulled"
	       else "payment link replaced by a newer link", "system")
	doc.save(ignore_permissions=True)


def expire_changes() -> None:
	"""Every minute: links and payments past their time, and proposals no
	reply carried in 24 hours, expire. The booking is never touched."""
	now = now_datetime()
	rows = frappe.get_all(DT, filters={"state": ("in", ("awaiting_holder", "awaiting_payment")),
	                                   "expires_at": ("<=", now)}, pluck="name", limit=500)
	rows += frappe.get_all(DT, filters={"state": "proposed", "creation": ("<=", add_to_date(now, hours=-LINK_HOURS))},
	                       pluck="name", limit=500)
	for name in rows:
		doc = frappe.get_doc(DT, name)
		was = doc.state
		doc.state = "expired"
		_event(doc, f"expired ({was})", "system")
		doc.save(ignore_permissions=True)
	if rows:
		frappe.db.commit()  # nosemgrep: frappe-manual-commit -- scheduler: persist the expiries


# ---------------------------------------------------------------------------
# The desk: see, approve (money back, a fee) and undo
# ---------------------------------------------------------------------------


@frappe.whitelist()
@require_perm(ac.DT, "reply_messages", scope={"request": DT})
def change_detail(request: str) -> dict:
	doc = frappe.get_doc(DT, request)
	return {
		"request": doc.name, "kind": doc.kind, "state": doc.state, "code": doc.code,
		"reservation": doc.reservation, "reference": doc.reference, "channel": doc.channel,
		"conversation": doc.conversation, "link_level": cint(doc.link_level),
		"payload": _json(doc.payload, {}), "preview": _json(doc.preview, {}) or None,
		"amount_due": flt(doc.amount_due), "refund_due": flt(doc.refund_due),
		"expires_at": str(doc.expires_at) if doc.expires_at else None,
		"applied_at": str(doc.applied_at) if doc.applied_at else None, "applied_by": doc.applied_by,
		"events": _json(doc.events, []),
		"can_undo": doc.state == "applied" and doc.kind != "cancel",
	}


@frappe.whitelist(methods=["POST"])
@require_perm("Reservation", "handle_stays", scope={"request": DT})
@retry_lost_race(turn=property_of(DT, "request"))
def approve_change(request: str, pin: str | None = None, supervisor_pin: str | None = None,
                   reason_code: str | None = None, waive_fee: int = 0) -> dict:
	"""A request waiting for a person: new dates with money back are applied
	and the difference refunded in the same step (refund_folio_payment, with
	its own permission and PIN); a cancellation with a fee is cancelled by
	the hotel's policy (waive_fee is the manager's) and what is left of the
	payment goes to a refund task."""
	name = frappe.db.get_value(DT, request, "name", for_update=True)
	doc = frappe.get_doc(DT, name)
	if doc.state != "needs_staff":
		ac._conflict(_("That change is not waiting for the desk."))
	who = _who()
	if doc.kind == "cancel":
		_recheck_cancel(doc, who)
		from kamra.authz import require_fee_waiver
		require_fee_waiver(waive_fee)
		paid = flt(frappe.db.get_value("Reservation", doc.reservation, "advance_paid"))
		fee = _cancel(doc, who, waive_fee=waive_fee)
		doc.refund_due = round(max(0.0, paid - fee), 2)
		_log(doc, f"cancelled, fee {fee:.2f}")
		_refund_task(doc, flt(doc.refund_due), _("cancelled; what is left after the fee", lang=kept_lang()))
		with kept_language():
			_applied(doc, who, _("cancelled with a fee of {0}").format(_money(doc.property, fee)))
		return {"state": "applied", "fee": fee}
	code = _apply_dates(doc, who)
	if code:
		ac._conflict(_("The change can't go ahead now: {0}").format(code))
	refund = flt(doc.refund_due)
	if refund > 0.005:
		from kamra import api
		folio = frappe.db.get_value("Folio", {"reservation": doc.reservation, "folio_type": "Guest"}, "name")
		row = _refundable_payment(folio, refund) if folio else None
		if not row:
			ac._conflict(_("No payment on this booking's folio covers the refund: refund it from the folio."))
		api.refund_folio_payment(folio, amount=refund, reason=f"{doc.name}: new dates", pin=pin,
		                         reason_code=reason_code, supervisor_pin=supervisor_pin,
		                         payment_row=row, idempotency_key=f"{doc.name}:refund")
		_event(doc, f"refunded {refund:.2f}", who)
	data = _json(doc.payload, {})
	_applied(doc, who, f"{data['check_in']} → {data['check_out']}")
	return {"state": "applied", "refunded": refund}


def _recheck_cancel(doc, who: str) -> None:
	"""Before a person applies a cancellation the holder confirmed: the
	booking is looked at again. Cancelled meanwhile (by hand, say), checked
	in, or a fee other than the one the holder confirmed: the request is
	failed - nothing charged, cancelled or refunded, the desk's bell rings -
	and a 409. What the request records is committed before the 409 (nothing
	else was written in this call), so it leaves the tray."""
	frappe.db.get_value("Reservation", doc.reservation, "name", for_update=True)  # no hand cancel meanwhile
	code, preview = _cancel_preview(doc.reservation)
	confirmed = _json(doc.preview, {})
	if not code and abs(flt(preview["fee"]) - flt(confirmed.get("fee"))) >= 0.01:
		code = "price_changed"
	if not code:
		return
	doc.update({"state": "failed", "code": code})
	_event(doc, f"failed when the desk applied it: {code}", who)
	doc.save(ignore_permissions=True)
	_bell(doc.property, lambda: _("A change the guest confirmed could not be applied on {0}: {1}").format(
		doc.reservation, code), doc.name)
	frappe.db.commit()  # nosemgrep: frappe-manual-commit -- keep the failed request; the 409 below rolls back the rest (nothing)
	frappe.throw(_("The booking changed since the guest confirmed ({0}): nothing was charged or cancelled. "
	               "Handle it from the booking.").format(code), ChangeConflict)


def _refundable_payment(folio: str, amount: float) -> str | None:
	"""The latest payment on the folio with at least `amount` not yet given back."""
	doc = frappe.get_doc("Folio", folio)
	for p in sorted(doc.payments, key=lambda p: p.idx, reverse=True):
		if flt(p.amount) <= 0 or p.payment_kind == "Security Deposit":
			continue
		left = flt(p.amount) + sum(flt(q.amount) for q in doc.payments if q.get("refund_of") == p.name)
		if left + 0.005 >= amount:
			return p.name
	return None


@frappe.whitelist(methods=["POST"])
@require_perm("Reservation", "handle_stays", scope={"request": DT})
@retry_lost_race(turn=property_of(DT, "request"))
def undo_change(request: str) -> dict:
	"""Put the booking back as it was before an applied change: the dates
	with their nightly rates and totals (if the rooms are still free and no
	night going back is already charged), or the ETA, late-arrival flag and
	special requests. A cancellation is not undone in Kamra. Money already
	moved goes to a refund task or the desk's bell."""
	name = frappe.db.get_value(DT, request, "name", for_update=True)
	doc = frappe.get_doc(DT, name)
	if doc.state != "applied" or doc.kind == "cancel":
		ac._conflict(_("Only an applied change of arrival, note or dates can be undone."))
	snap = _json(doc.snapshot, {})
	who = _who()
	if doc.kind in ("arrival", "note"):
		frappe.db.set_value("Reservation", doc.reservation, {
			"eta": snap.get("eta"), "late_arrival": cint(snap.get("late_arrival")),
			"special_requests": snap.get("special_requests")})
	else:
		_undo_dates(doc, snap)
		if flt(doc.amount_due) > 0.005:
			_refund_task(doc, flt(doc.amount_due), _("a paid change of dates was undone", lang=kept_lang()))
		if flt(doc.refund_due) > 0.005:
			_bell(doc.property, lambda: _("A change with a refund was undone on {0}: the guest owes {1} again").format(
				doc.reservation, _money(doc.property, doc.refund_due)), doc.name, module="finance")
	doc.state = "undone"
	_event(doc, "undone", who)
	doc.save(ignore_permissions=True)
	_log(doc, "undone")
	return {"state": "undone"}


def _undo_dates(doc, snap: dict) -> None:
	data = _json(doc.payload, {})
	res = frappe.get_doc("Reservation", doc.reservation)
	if (str(res.check_in_date), str(res.check_out_date)) != (data["check_in"], data["check_out"]):
		ac._conflict(_("The booking changed since; undo it from the booking."))
	from kamra.folio import charged_nights
	going = {n["stay_date"] for n in snap.get("night_rates") or []}
	if set(charged_nights(res.name)) - going:
		ac._conflict(_("A night of the change is already charged; undo it from the booking."))
	res.check_in_date, res.check_out_date = snap["check_in"], snap["check_out"]
	res.set("night_rates", snap.get("night_rates") or [])
	for key in ("amount_before_tax", "tax_amount", "amount_after_tax", "discount_amount"):
		res.set(key, snap.get(key))
	res.rate_lock_key = res.rate_lock_key_for(res.quote_inputs())  # the snapshot's rates stay locked
	if snap.get("room") and not res.room:
		res.room = snap["room"]  # left for the new dates; back to it if nobody took it
		if not _quiet(res.validate_no_overlap):
			res.room = None
	res.flags.ignore_permissions = True
	frappe.db.savepoint("assistant_change_undo")
	try:
		res.save()
	except frappe.ValidationError:
		frappe.db.rollback(save_point="assistant_change_undo")
		frappe.local.message_log = []
		ac._conflict(_("The old dates are no longer free."))


# ---------------------------------------------------------------------------
# Privacy
# ---------------------------------------------------------------------------


def erase(reservations: list[str], conversations: list[str]) -> None:
	"""privacy.erase_guest (through assistant_conversations.on_action_log):
	the requests of the guest's bookings or WhatsApp numbers go - they hold
	the number, a note's text and the booking's special requests."""
	if reservations:
		frappe.db.delete(DT, {"reservation": ("in", reservations)})
	if conversations:
		frappe.db.delete(DT, {"channel": "whatsapp", "conversation": ("in", conversations)})


def prune(property: str, cutoff) -> None:
	"""Closed requests older than the property's message retention go."""
	frappe.db.delete(DT, {"property": property, "state": ("not in", OPEN), "modified": ("<", cutoff)})
