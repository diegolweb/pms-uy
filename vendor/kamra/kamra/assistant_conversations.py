"""A connected assistant that answers guest messages, under Kamra's rules.

Kamra stays the only inbox and the only door to the channels: an assistant
outside Kamra (its own service, its own model) is told of each new guest
message and may read the conversation, propose a reply (a draft the desk
sends), send one, hand the conversation to the desk or open a request. What
it may do is decided here, not by the assistant:

- Messaging Assistant Settings, one per property: a main switch and, per
  platform (Booking.com, Expedia, Airbnb, WhatsApp), Off, Draft or Auto. No
  row means all off. `send` answers 409 unless the platform is in Auto.
- Assistant Conversation, one per conversation: active, paused (a staff reply
  pauses it 24 hours; a pause from the inbox lasts until it is given back) or
  escalated (handed to the desk until given back, or 24 hours without a staff
  message). Only active conversations reach the assistant.

The notice. When a guest writes (OTA through channel_messages._sync_thread,
WhatsApp through whatsapp._handle_inbound) and the assistant is on for that
platform and conversation, Kamra calls every `kamra_on_guest_message` hook of
the installed apps after the commit, with one dict: ids and counts, never the
guest's text. The app that implements it queues; it does no network inside.

Never the guest's text in Kamra: the OTA messages are read live from Channex
(channel_messages), and Assistant Conversation keeps only the hotel's draft and
the hand-over summary, cleared after the property's message retention period
and when a guest is erased.

The assistant calls in with a service account scoped `guest.messages`
(service_accounts.SCOPES); the inbox methods are the desk's, on the
`reply_messages` permission like the OTA inbox.
"""

from __future__ import annotations

import hashlib
import json
import mimetypes
from datetime import datetime, timedelta, timezone
from functools import partial
from urllib.parse import urlsplit

import frappe
from frappe import _
from frappe.utils import add_to_date, cint, get_datetime, now_datetime

from kamra.authz import require_perm
from kamra.lost_race import retry_lost_race
from kamra.panel_language import kept_language
from kamra.realtime import messages_changed

DT = "Assistant Conversation"
SETTINGS = "Messaging Assistant Settings"
HOOK = "kamra_on_guest_message"
# a desk answer to a hand-over for missing information (an app learns from it)
STAFF_HOOK = "kamra_on_staff_answer"
CHANNELS = ("ota", "whatsapp")
# the provider of a conversation (Channex's, or WhatsApp) -> its mode field
MODE_FIELDS = {"BookingCom": "mode_booking", "Expedia": "mode_expedia", "AirBNB": "mode_airbnb",
               "WhatsApp": "mode_whatsapp"}
MODES = {"Off": "off", "Draft": "draft", "Auto": "auto"}
REASONS = ("guest_asked", "topic", "unsure", "media", "upset", "loop", "guard", "safety",
           "self_service", "other", "missing_info")
STAFF_SOURCES = ("kamra", "external")
PAUSE_HOURS = 24
PENDING_MINUTES = 5
RETENTION_DAYS = 90
MAX_TEXT = 4000
MAX_META = 4096
MAX_SUMMARY = 1000
MAX_SUBJECT = 140
MAX_DETAIL = 2000
KEEP_MESSAGES = 200
KEEP_KEYS = 100
OTA_MESSAGES = 100
WA_MESSAGES = 200
# what whatsapp._handle_inbound stores as the text of a message without one:
# Meta's type -> the kind the assistant sees
WA_KINDS = {"text": "text", "audio": "audio", "voice": "audio", "image": "image", "sticker": "image",
            "document": "document", "location": "location"}
_WA_TYPE_WORDS = frozenset(WA_KINDS) | {"video", "contacts", "reaction", "interactive", "button",
                                        "order", "system", "unsupported", "unknown", "edit", "revoke"}
_DRAFT_CLEARED = {"draft_id": None, "draft_text": None, "draft_meta": None, "draft_at": None,
                  "draft_read_until": None}
_PENDING_CLEARED = {"pending_since": None, "pending_rung": 0}


class AssistantConflict(frappe.ValidationError):
	"""The mode or the conversation's state does not allow it (409)."""

	http_status_code = 409


class AssistantChannelError(frappe.ValidationError):
	"""Channex or Meta did not take the message (502)."""

	http_status_code = 502


# ---------------------------------------------------------------------------
# Small pieces
# ---------------------------------------------------------------------------


def row_name(property: str, channel: str, conversation: str) -> str:
	"""Assistant Conversation's name: the same three always give the same
	name, so two writers racing to create a row collide instead of doubling."""
	raw = "\x1f".join((str(property or ""), str(channel or ""), str(conversation or "")))
	return "AC-" + hashlib.sha256(raw.encode()).hexdigest()[:20]


def _channel(channel: str) -> str:
	value = str(channel or "").strip().lower()
	if value not in CHANNELS:
		frappe.throw(_("Unknown channel: {0}").format(str(channel)[:40]))
	return value


def _digits(number: str) -> str:
	text = str(number or "").strip()
	text = text[1:] if text.startswith("+") else text
	return text if text.isdigit() and 6 <= len(text) <= 18 else ""


def _canon(channel: str, conversation: str) -> str:
	"""An OTA thread id as it is; a WhatsApp number in E.164 with its +, or
	the BSUID of a guest Meta gives no number for, as it is."""
	if channel == "whatsapp":
		from kamra.whatsapp import is_bsuid
		value = str(conversation or "").strip()
		if is_bsuid(value):
			return value
		digits = _digits(value)
		return f"+{digits}" if digits else ""
	return str(conversation or "").strip()


def _forms(number: str) -> list[str]:
	"""Meta stores a number without the plus, the desk may send with it; a
	BSUID has one form."""
	from kamra.whatsapp import is_bsuid
	value = str(number or "").strip()
	if is_bsuid(value):
		return [value]
	digits = _digits(value)
	return [digits, f"+{digits}"] if digits else []


def _json_list(value) -> list:
	if isinstance(value, list):
		return value
	try:
		data = json.loads(value or "[]")
	except (TypeError, ValueError):
		return []
	return data if isinstance(data, list) else []


def _utc(stamp: datetime) -> str:
	return stamp.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _iso_local(value) -> str | None:
	"""A Kamra datetime (the site's time, naive) in UTC ISO 8601."""
	if not value:
		return None
	from zoneinfo import ZoneInfo

	from frappe.utils import get_system_timezone
	return _utc(get_datetime(value).replace(tzinfo=ZoneInfo(get_system_timezone())))


def _iso_channex(value) -> str | None:
	"""A Channex timestamp (UTC, maybe without its zone) in UTC ISO 8601."""
	try:
		stamp = datetime.fromisoformat(str(value or "").strip().replace("Z", "+00:00"))
	except ValueError:
		return None
	return _utc(stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc))


def _iso_unix(value) -> str:
	"""Meta's message timestamp (unix seconds) in UTC ISO 8601; now if absent."""
	try:
		return _utc(datetime.fromtimestamp(int(value), timezone.utc))
	except (TypeError, ValueError, OverflowError, OSError):
		return _utc(datetime.now(timezone.utc))


def _mime(attachment) -> str:
	if isinstance(attachment, dict):
		for key in ("content_type", "mime_type", "type"):
			if "/" in str(attachment.get(key) or ""):
				return str(attachment[key]).lower()
		attachment = attachment.get("url") or attachment.get("file") or attachment.get("path") or ""
	return (mimetypes.guess_type(urlsplit(str(attachment or "")).path)[0] or "").lower()


def ota_kind(text, attachments) -> str:
	"""image (all attachments images) or document, with or without a text
	beside it, as WhatsApp's captions; text; or other, with neither."""
	files = attachments if isinstance(attachments, list) else []
	if not files:
		return "text" if str(text or "").strip() else "other"
	return "image" if all(_mime(f).startswith("image/") for f in files) else "document"


def assistant_message_ids(property: str, thread: str) -> set[str]:
	"""The ids of the OTA messages the assistant sent in this thread."""
	return set(_json_list(frappe.db.get_value(DT, row_name(property, "ota", thread), "assistant_messages")))


def whatsapp_kind(meta_type) -> str:
	return WA_KINDS.get(str(meta_type or "").lower(), "other")


def _text(text, limit: int = MAX_TEXT) -> str:
	value = str(text or "").strip()
	if not value:
		frappe.throw(_("Nothing to send."))
	if len(value) > limit:
		frappe.throw(_("Too long: at most {0} characters.").format(limit))
	return value


def _meta(meta) -> str | None:
	"""The assistant's own note on a draft: JSON, opaque to Kamra, ≤ 4 KB."""
	if meta in (None, "", {}):
		return None
	if isinstance(meta, str):
		try:
			meta = json.loads(meta)
		except ValueError:
			frappe.throw(_("meta must be JSON."))
	out = json.dumps(meta, ensure_ascii=False, separators=(",", ":"), default=str)
	if len(out.encode()) > MAX_META:
		frappe.throw(_("Too long: at most {0} characters.").format(MAX_META))
	return out


def _conflict(message: str):
	frappe.throw(message, AssistantConflict)


# ---------------------------------------------------------------------------
# Settings and state
# ---------------------------------------------------------------------------


def mode_for(property: str, provider: str | None) -> str:
	"""off, draft or auto for this platform at this property; off with the
	main switch off, with no settings, or for a platform it does not know."""
	field = MODE_FIELDS.get(str(provider or ""))
	if not field or not property:
		return "off"
	row = frappe.db.get_value(SETTINGS, {"property": property}, ["enabled", field], as_dict=True)
	if not row or not cint(row.enabled):
		return "off"
	return MODES.get(row.get(field) or "Off", "off")


def assistant_active(property: str, provider: str) -> bool:
	"""The assistant takes this platform at this property (Draft or Auto)."""
	return mode_for(property, provider) != "off"


def effective_state(row, now=None) -> str:
	"""active, paused or escalated as of `now`: a timed pause ends at
	state_until; a pause without one (from the inbox) lasts until resume; a
	hand-over ends 24 hours after max(escalated_at, last_staff_reply_at)."""
	if not row:
		return "active"
	now = get_datetime(now) if now else now_datetime()
	state = row.get("state") or "active"
	if state == "paused":
		until = row.get("state_until")
		return "active" if until and get_datetime(until) <= now else "paused"
	if state == "escalated":
		marks = [get_datetime(v) for v in (row.get("escalated_at"), row.get("last_staff_reply_at")) if v]
		if marks and max(marks) + timedelta(hours=PAUSE_HOURS) <= now:
			return "active"
		return "escalated"
	return "active"


def _row(property: str, channel: str, conversation: str, *, lock: bool = False):
	name = row_name(property, channel, conversation)
	return frappe.db.get_value(DT, name, "*", as_dict=True, for_update=lock)


def _ensure(property: str, channel: str, conversation: str, provider: str | None,
            reservation: str | None, guest: str | None = None) -> str:
	"""The conversation's row, created if missing (two creators: one wins).
	Its guest - the one given (a WhatsApp number's) or the reservation's -
	is kept up to date: erasing that guest finds the row by it (on_action_log),
	because erase_guest has already emptied the numbers of their messages."""
	name = row_name(property, channel, conversation)
	if not guest and reservation:
		guest = frappe.db.get_value("Reservation", reservation, "guest")
	row = frappe.db.get_value(DT, name, ["name", "guest"], as_dict=True)
	if not row:
		try:
			frappe.get_doc({"doctype": DT, "property": property, "channel": channel,
			                "conversation": conversation, "provider": provider or "",
			                "reservation": reservation or None, "guest": guest or None, "state": "active",
			                "assistant_messages": "[]", "sent_keys": "[]"}).insert(ignore_permissions=True)
		except frappe.DuplicateEntryError:
			pass  # the other writer made it
	elif guest and row.guest != guest:
		frappe.db.set_value(DT, name, "guest", guest, update_modified=False)
	return name


def _facts(property: str, channel: str, conversation: str) -> frappe._dict | None:
	"""What Kamra knows of a conversation of this property, or None when it
	has none (another hotel's thread, a number that never wrote here):
	provider, reservation, and the thread row (ota) or the stored number
	(whatsapp, as Meta wrote it)."""
	conv = _canon(channel, conversation)
	if not conv:
		return None
	if channel == "ota":
		from kamra import channel_messages as cmsg
		thread = frappe.db.get_value(cmsg.DT, conv, cmsg._FIELDS + ["property"], as_dict=True)
		if not thread or thread.property != property:
			return None
		return frappe._dict(property=property, channel=channel, conversation=conv,
		                    provider=thread.provider, reservation=thread.reservation, thread=thread)
	forms = _forms(conv)
	rows = frappe.get_all("WhatsApp Message", filters={"property": property},
	                      or_filters=[["from_number", "in", forms], ["to_number", "in", forms]],
	                      fields=["direction", "from_number", "to_number", "reservation", "guest"],
	                      order_by="creation desc", limit=50)
	if not rows:
		return None
	inbound = [r.from_number for r in rows if r.direction == "Inbound" and r.from_number in forms]
	number = inbound[0] if inbound else next((r.to_number for r in rows if r.to_number in forms), forms[0])
	reservation = next((r.reservation for r in rows if r.reservation), None)
	guest = next((r.guest for r in rows if r.guest), None)
	from kamra.agents_channels import phone_shared
	from kamra.whatsapp import is_bsuid
	if not is_bsuid(number) and phone_shared(f"+{number.lstrip('+')}", property):
		# a number of different people: earlier messages may be another
		# guest's, so nobody's booking is talked about on it
		reservation = guest = None
	return frappe._dict(property=property, channel=channel, conversation=conv, provider="WhatsApp",
	                    reservation=reservation, guest=guest, number=number)


def _conversation(property: str, channel: str, conversation: str) -> frappe._dict:
	"""The conversation, or 403: another property's and an unknown one look the same."""
	facts = _facts(property, _channel(channel), conversation)
	if not facts:
		frappe.throw(_("Conversation not found."), frappe.PermissionError)
	return facts


def _remember(row, message_id: str, key: str = "") -> dict:
	"""Values that mark message_id as the assistant's (and key as used)."""
	ids = [i for i in _json_list(row.get("assistant_messages")) if i != message_id] + [message_id]
	values = {"assistant_messages": json.dumps(ids[-KEEP_MESSAGES:])}
	if key:
		keys = [k for k in _json_list(row.get("sent_keys")) if isinstance(k, list) and k and k[0] != key]
		values["sent_keys"] = json.dumps((keys + [[key, message_id]])[-KEEP_KEYS:])
	return values


def _sent(row, key: str) -> str | None:
	for item in _json_list(row.get("sent_keys")):
		if isinstance(item, list) and len(item) == 2 and item[0] == key:
			return str(item[1])
	return None


# ---------------------------------------------------------------------------
# Who wrote: the guest (the notice) and the staff (the pause)
# ---------------------------------------------------------------------------


def _hook_paths(hook: str = HOOK) -> list[str]:
	return list(frappe.get_hooks(hook) or [])


def _run_hooks(body: dict, hook: str = HOOK) -> None:
	"""After the commit: each app's `hook` (kamra_on_guest_message, with the
	notice; kamra_on_staff_answer, with the desk's answer). A hook that fails
	is logged and the others still run."""
	for path in _hook_paths(hook):
		try:
			frappe.get_attr(path)(dict(body))
		except Exception:
			frappe.log_error(title=f"{hook} failed: {path}"[:140],
			                 message=f"event_id={body.get('event_id')} property={body.get('property')}\n"
			                         + frappe.get_traceback(with_context=False))


def _after_commit(fn) -> None:
	frappe.db.after_commit.add(fn)


def on_guest_message(property, channel, conversation, *, provider, reservation, message_count,
                     message_type, occurred_at, event_id, guest=None) -> bool:
	"""A new guest message: tell the assistant (after the commit) when it is
	on for this platform and the conversation is active. Creates the row,
	notes pending_since in Auto (watch_pending rings the desk if the
	assistant does nothing in 5 minutes). True if it told the assistant."""
	conversation = _canon(channel, conversation)
	if not conversation or mode_for(property, provider) == "off":
		return False
	name = _ensure(property, channel, conversation, provider, reservation, guest)
	row = frappe.db.get_value(DT, name, "*", as_dict=True)
	if row.last_event_id == event_id:
		return False  # the same message seen again (a webhook Meta retried)
	state = effective_state(row)
	values = {"last_event_id": event_id, "provider": provider or row.provider}
	if reservation:
		values["reservation"] = reservation
	if state != row.state:
		values.update(state=state, state_until=None)
	if state != "active":
		frappe.db.set_value(DT, name, values)
		return False
	if mode_for(property, provider) == "auto" and (not row.pending_since or cint(row.pending_rung)):
		# a bell that already rang was for the messages before this one
		values.update(pending_since=now_datetime(), pending_rung=0)
	frappe.db.set_value(DT, name, values)
	body = {"event_id": event_id, "property": property, "channel": channel,
	        "conversation": conversation, "provider": provider, "reservation": reservation or None,
	        "message_count": cint(message_count), "message_type": message_type,
	        "occurred_at": occurred_at}
	_after_commit(partial(_run_hooks, body))
	return True


def ota_guest_message(property: str, thread: str, provider: str, reservation: str | None,
                      count: int, last: dict) -> bool:
	"""channel_messages._sync_thread's one call for a new guest message:
	tell the assistant. True when the desk's bell rings now - always, except
	in Auto with the assistant told (then watch_pending or escalate ring it)."""
	last = last if isinstance(last, dict) else {}
	told = on_guest_message(
		property, "ota", thread, provider=provider, reservation=reservation, message_count=count,
		message_type=ota_kind(last.get("message"), last.get("attachments")),
		occurred_at=_iso_channex(last.get("inserted_at")) or _utc(datetime.now(timezone.utc)),
		event_id=f"ota:{thread}:{cint(count)}")
	return not (told and mode_for(property, provider) == "auto")


def whatsapp_guest_message(property: str, from_number: str, reservation: str | None,
                           msg: dict) -> tuple[bool, bool]:
	"""whatsapp._handle_inbound's one call, after the message is logged and
	an opt-out word filtered: tell the assistant. (the assistant takes
	WhatsApp here, so no Service Ticket per text: it opens one with
	create_request when the guest needs the desk; the desk's bell rings now:
	always, except in Auto with the assistant told, as ota_guest_message)."""
	number = _canon("whatsapp", from_number)
	told = False
	if number and msg.get("id"):
		forms = _forms(number)
		count = sum(frappe.db.count("WhatsApp Message", {"property": property, field: ("in", forms)})
		            for field in ("from_number", "to_number"))
		guest = frappe.db.get_value("WhatsApp Message", {"property": property, "from_number": ("in", forms),
		                                                 "guest": ("is", "set")}, "guest", order_by="creation desc")
		told = on_guest_message(property, "whatsapp", number, provider="WhatsApp", reservation=reservation,
		                        message_count=count, message_type=whatsapp_kind(msg.get("type")),
		                        occurred_at=_iso_unix(msg.get("timestamp")), event_id=f"wa:{msg.get('id')}",
		                        guest=guest)
	mode = mode_for(property, "WhatsApp")
	return mode != "off", not (told and mode == "auto")


@kept_language()
def ring_guest_message(property: str, channel: str, conversation: str, provider: str | None,
                       reservation: str | None) -> None:
	"""The front-desk bell for a guest message: who wrote and where, never what."""
	from kamra import channel_messages as cmsg
	from kamra.notifications import record
	if channel == "ota":
		who = cmsg.bell_guest_of(conversation, reservation, provider)
	else:
		conversation = _canon(channel, conversation) or conversation
		who = (frappe.db.get_value("Reservation", reservation, "guest_name") if reservation
		       else None) or _("Guest from {0}").format("WhatsApp")
	doctype, ref = _bell_reference(frappe._dict(channel=channel, conversation=conversation),
	                               row_name(property, channel, conversation))
	record(property, "front-desk", _("New message from {0}: {1}").format(cmsg.platform(provider), who),
	       doctype=doctype, name=ref, route=_route(channel, conversation))


def _staff_answer(row, *, source: str, at, text: str, now) -> dict:
	"""The desk answered a hand-over for missing information: once per hand-over,
	each app's kamra_on_staff_answer hears of it after the commit (what was
	missing and, when Kamra has it, what the desk said). The values to add to
	the caller's update ({} when nothing is due). `row` is as it was before
	this answer."""
	if effective_state(row, now) != "escalated" or row.get("escalated_reason") != "missing_info":
		return {}
	hooked, escalated = row.get("answer_hooked_at"), row.get("escalated_at")
	if hooked and not (escalated and get_datetime(hooked) < get_datetime(escalated)):
		return {}  # this hand-over's answer was told already
	body = {"property": row.property, "channel": row.channel, "conversation": row.conversation,
	        "provider": row.provider, "missing": row.escalated_summary or "", "source": source,
	        "at": _iso_local(at), "text": str(text or "")[:MAX_TEXT]}
	_after_commit(partial(_run_hooks, body, hook=STAFF_HOOK))
	return {"answer_hooked_at": now}


# Callers: channel_messages.reply, whatsapp.reply and guest_contact ("kamra"), channel_messages._sync_thread and
# whatsapp._handle_echoes - the WhatsApp Business app on the phone, in coexistence ("external").
def staff_replied(property: str, channel: str, conversation: str, *, source: str, at=None,
                  text: str = "") -> None:
	"""THE entry point for a staff reply, from Kamra or from outside (the
	extranet, the Airbnb app, the WhatsApp Business app):
	pauses the assistant 24 hours from `at` (now if not given), notes who
	and when, drops the current draft. A hand-over stays a hand-over (its 24
	hours count from this reply); a pause from the inbox stays until resumed.
	A site that never set the assistant up keeps no row. `text` is what the
	desk said ("" when Kamra does not have it): for kamra_on_staff_answer."""
	if source not in STAFF_SOURCES:
		raise ValueError(f"source must be one of {STAFF_SOURCES}")
	conversation = _canon(channel, conversation)
	if not conversation:
		return
	if channel == "whatsapp":
		from kamra.channel_messages import ANSWER_GAP
		from kamra.whatsapp import settle
		settle(property, conversation, (get_datetime(at) if at else now_datetime()) - ANSWER_GAP)
	name = row_name(property, channel, conversation)
	if not frappe.db.exists(DT, name):
		if not frappe.db.exists(SETTINGS, {"property": property}):
			return
		facts = _facts(property, channel, conversation)
		_ensure(property, channel, conversation,
		        facts.provider if facts else ("WhatsApp" if channel == "whatsapp" else None),
		        facts.reservation if facts else None, facts.get("guest") if facts else None)
	row = frappe.db.get_value(DT, name, "*", as_dict=True)
	now = now_datetime()
	at = get_datetime(at) if at else now
	last = max([at] + ([get_datetime(row.last_staff_reply_at)] if row.last_staff_reply_at else []))
	values = {"last_staff_reply_at": last, "last_staff_reply_source": source,
	          **_DRAFT_CLEARED, **_PENDING_CLEARED}
	state = effective_state(row, now)
	values.update(_staff_answer(row, source=source, at=at, text=text, now=now))
	if state == "escalated" or (state == "paused" and not row.state_until):
		pass  # a hand-over, or a pause from the inbox: the staff reply does not shorten it
	else:
		until = at + timedelta(hours=PAUSE_HOURS)
		if state == "paused" and get_datetime(row.state_until) > until:
			until = get_datetime(row.state_until)
		values.update(state="paused", state_until=until)
	frappe.db.set_value(DT, name, values)


# ---------------------------------------------------------------------------
# Reading a conversation
# ---------------------------------------------------------------------------


def _sort_out_thread(facts, items: list[dict], assistant_ids: set) -> frappe._dict:
	"""channel_messages.sort_out with what the index already knows of the thread."""
	from kamra import channel_messages as cmsg
	answered = get_datetime(facts.thread.answered_guest_at) if facts.thread.answered_guest_at else None
	return cmsg.sort_out(items, answered=answered, mine=assistant_ids,
	                     since=cmsg._local_to_utc(facts.thread.last_message_at) if answered else None)


def _ota_messages(facts, assistant_ids: set) -> tuple[list[dict], bool]:
	"""The thread's messages and whether the guest waits for an answer."""
	from kamra import channel_messages as cmsg
	from kamra.channels import channex
	conn = cmsg._connection(facts.property)
	if not conn:
		return [], False
	try:
		items = cmsg.read_thread(conn, facts.conversation, limit=OTA_MESSAGES)
	except channex.ChannexMessagingOff:
		return [], False
	except channex.ChannexError as exc:
		detail = getattr(exc, "detail", "") or type(exc).__name__
		frappe.throw(_("Could not read the conversation from Channex: {0}").format(str(detail)[:200]),
		             AssistantChannelError)
	seen = _sort_out_thread(facts, items, assistant_ids)
	out = []
	for m in items:
		out.append({
			"id": m["id"], "sender": m["sender"],
			"by": ("assistant" if m["id"] in assistant_ids else
			       "automatic" if m["id"] in seen.automatic else "staff") if m["sender"] == "property" else None,
			"text": m["text"], "at": _iso_channex(m["inserted_at"]),
			"kind": ota_kind(m["text"], m["attachments"]),
		})
	return out, seen.waiting


def _wa_rows(facts, fields: list[str], limit: int) -> list:
	forms = _forms(facts.conversation)
	rows = frappe.get_all("WhatsApp Message", filters={"property": facts.property},
	                      or_filters=[["from_number", "in", forms], ["to_number", "in", forms]],
	                      fields=fields, order_by="creation desc", limit=limit)
	return list(reversed(rows))


def _wa_messages(facts, assistant_ids: set) -> tuple[list[dict], bool, bool]:
	"""The messages, whether Meta's 24-hour window is open and whether the
	guest waits for an answer."""
	from kamra import channel_messages as cmsg
	from kamra.whatsapp import desk_templates, media_live
	from kamra.whatsapp_changes import EVENTS, FIELDS, fold
	kept = _wa_rows(facts, [*FIELDS, "media_id", "transcript", "template_name", "answered"], WA_MESSAGES)
	day = add_to_date(now_datetime(), hours=-PAUSE_HOURS)
	window = any(r.direction == "Inbound" and r.message_type not in EVENTS and get_datetime(r.creation) > day
	             for r in kept)
	waiting = any(r.direction == "Inbound" and not cint(r.answered) for r in kept)
	# a reaction, an edit and a deletion are read on their message; of one that is not here, only its new text
	rows = [r for r in fold(kept) if r.message_type not in EVENTS or (r.message_type == "Edit" and r.content)]
	by_desk = desk_templates(facts.property)
	automatic = {r.name for r in rows if r.message_type == "Template" and r.template_name not in by_desk}
	automatic |= cmsg.sort_out(
		[{"id": r.name, "sender": "guest" if r.direction == "Inbound" else "property",
		  "inserted_at": get_datetime(r.creation).isoformat()} for r in rows if r.name not in automatic],
		mine=assistant_ids).automatic
	# what the guest edited or deleted is news: its id is the notice's, so an answer under way is written again, and what
	# an edit says now was said then (after the hotel's answer to what it said before; answering it reaches there)
	news = {r.refers_to: r.name for r in kept
	        if r.refers_to and r.direction == "Inbound" and r.message_type in ("Edit", "Deleted")}
	for r in rows:
		if r.direction == "Inbound" and r.edited_at:
			r.creation = max(r.creation, r.edited_at)
	rows.sort(key=lambda r: (r.creation, str(r.name)))
	out = []
	for r in rows:
		inbound = r.direction == "Inbound"
		text = str(r.content or "")
		word = text.strip().lower()
		kind = "text"
		if r.deleted:
			kind, text = "other", ""
		elif r.message_type and r.message_type not in ("Text", "Template", "Edit"):
			# a photo, a voice note...: its type; the text is its caption, if any
			kind = whatsapp_kind(r.message_type.lower())
			if word in _WA_TYPE_WORDS:
				text = ""
		elif inbound and word in _WA_TYPE_WORDS and word != "text":
			# rows from before HR-388 kept Meta's type as the text, typed Text
			kind, text = whatsapp_kind(word), ""
		message = {
			"id": (inbound and news.get(r.meta_message_id)) or r.name, "sender": "guest" if inbound else "property",
			"by": None if inbound else ("assistant" if r.name in assistant_ids else
			                            "automatic" if r.name in automatic else "staff"),
			"text": text, "at": _iso_local(r.creation), "kind": kind,
		}
		if inbound and r.message_type == "Audio":
			# a voice note: its transcript once the assistant has given it, and whether
			# Meta still keeps the audio for `media`
			message.update(text=str(r.transcript or ""), media=not r.deleted and media_live(r.media_id, r.creation))
		if r.deleted:
			message["deleted"] = True
		if r.edited_at:
			message["edited_at"] = _iso_local(r.edited_at)
		if r.reactions:
			message["reactions"] = r.reactions
		out.append(message)
	return out, window, waiting


def _stay(property: str, reservation: str | None) -> dict | None:
	"""The booking as the assistant may see it: no contact, no notes, no list."""
	if not reservation:
		return None
	r = frappe.db.get_value("Reservation", reservation, [
		"property", "guest", "check_in_date", "check_out_date", "nights", "room_type", "adults",
		"children", "status", "source", "ota_collect"], as_dict=True)
	if not r or r.property != property:
		return None
	return {
		"first_name": frappe.db.get_value("Guest", r.guest, "first_name") if r.guest else None,
		"check_in": str(r.check_in_date) if r.check_in_date else None,
		"check_out": str(r.check_out_date) if r.check_out_date else None,
		"nights": cint(r.nights),
		"room_type": (frappe.db.get_value("Room Type", r.room_type, "room_type_name") or r.room_type)
		if r.room_type else None,
		"adults": cint(r.adults), "children": cint(r.children),
		"status": r.status, "source": r.source, "who_collects": r.ota_collect or None,
	}


# ---------------------------------------------------------------------------
# Sending
# ---------------------------------------------------------------------------


def _as_sent(facts, text: str) -> str:
	"""The text as the conversation's channel gets it (channel_messages.outgoing)."""
	from kamra import channel_messages as cmsg
	return cmsg.outgoing(facts.property, facts.provider, facts.reservation, text) if facts.channel == "ota" else text


def _deliver(facts, text: str, answers: datetime | None = None) -> tuple[str, datetime]:
	"""Send through the conversation's channel as the desk's reply box does:
	(message id, when). 502 if the channel does not take it. In OTA the
	index moves as after a desk reply, so the next pass does not take it for
	a reply from outside. `answers` (naive UTC): the guest messages up to then
	are the ones it answers; without it, those written ANSWER_GAP before."""
	from kamra import channel_messages as cmsg
	if facts.channel == "ota":
		from kamra.channels import channex
		platform = cmsg.platform(facts.provider)
		conn = cmsg._connection(facts.property)
		if not conn:
			frappe.throw(_("{0} did not accept the message: {1}").format(platform, "no Channex connection"),
			             AssistantChannelError)
		try:
			created = channex.send_thread_message(conn, facts.conversation, _as_sent(facts, text))
		except channex.ChannexError as exc:
			detail = getattr(exc, "detail", "") or str(getattr(exc, "status", "")) or type(exc).__name__
			frappe.throw(_("{0} did not accept the message: {1}").format(platform, str(detail)[:200]),
			             AssistantChannelError)
		values = cmsg.sent_values(facts.conversation, created, answers)
		frappe.db.set_value(cmsg.DT, facts.conversation, values)
		messages_changed(facts.property)
		frappe.cache.delete_value(cmsg._LIVE.format(connection=conn.name))
		return str(created.get("id") or ""), values["last_message_at"]
	from kamra import whatsapp
	out = whatsapp.send_text(facts.property, facts.number, text, guest=facts.get("guest"),
	                         reservation=facts.reservation)
	if not out.get("sent"):
		frappe.throw(_("{0} did not accept the message: {1}").format(
			"WhatsApp", str(out.get("detail") or out.get("reason") or "")[:300]), AssistantChannelError)
	whatsapp.settle(facts.property, facts.conversation,
	                cmsg._local(answers.isoformat() + "+00:00") if answers else now_datetime() - cmsg.ANSWER_GAP)
	filters = {"property": facts.property, "direction": "Outbound", "to_number": facts.number}
	if out.get("detail"):
		filters["meta_message_id"] = out["detail"]
	logged = frappe.get_all("WhatsApp Message", filters=filters, fields=["name", "creation"],
	                        order_by="creation desc", limit=1)
	return (logged[0].name, get_datetime(logged[0].creation)) if logged else ("", now_datetime())


# ---------------------------------------------------------------------------
# The contract: what the connected assistant calls (scope guest.messages)
# ---------------------------------------------------------------------------


@frappe.whitelist()
@require_perm(DT, "assistant_api")
def context(property: str, channel: str, conversation: str) -> dict:
	"""The conversation as the assistant may see it: its state and mode, the
	messages (oldest first; OTA live from Channex) and the booking, without
	the guest's contact, documents, notes or list status."""
	facts = _conversation(property, channel, conversation)
	row = _row(property, facts.channel, facts.conversation)
	ids = set(_json_list(row.assistant_messages)) if row else set()
	window = None
	if facts.channel == "ota":
		messages, waiting = _ota_messages(facts, ids)
	else:
		messages, window, waiting = _wa_messages(facts, ids)
	conversation = {
		"channel": facts.channel, "provider": facts.provider,
		"state": effective_state(row), "mode": mode_for(property, facts.provider),
		"whatsapp_window_open": window,
		# the guest's last message has no answer yet: an automatic one does not count (HR-453)
		"guest_waiting": waiting,
		"last_staff_reply_at": _iso_local(row.last_staff_reply_at) if row else None,
		# what the assistant may propose here (kamra.assistant_changes)
		"changes": assistant_changes().conversation_changes(property, facts),
	}
	conversation.update(_listing(facts))
	return {
		"conversation": conversation,
		"messages": messages,
		"reservation": _stay(property, facts.reservation),
		# what it already asked the desk for this booking, so it does not ask twice (HR-453)
		"requests": [r.subject for r in _open_requests(facts.reservation)],
	}


def _listing(facts) -> dict:
	"""An Airbnb inquiry with no booking (HR-475): the listing the guest
	writes from, as its room type, with what they picked there ("listing"),
	and the room types the hotel has listed on that Airbnb channel, with
	their listing links ("platform_room_types"; absent when Channex could not
	say). Anything else (Booking.com, Expedia, WhatsApp, a booked Airbnb
	thread, a listing with no room type): {}, the context as before."""
	if facts.channel != "ota" or facts.provider != "AirBNB" or facts.reservation:
		return {}
	from kamra import channel_messages as cmsg
	inquiry = cmsg.inquiry_of((facts.get("thread") or {}).get("airbnb_inquiry"))
	room_type = (inquiry or {}).get("room_type")
	if not room_type:
		return {}
	out = {"listing": {
		"room_type": room_type,
		"room_type_name": frappe.db.get_value("Room Type", room_type, "room_type_name") or room_type,
		"check_in": inquiry.get("check_in"), "check_out": inquiry.get("check_out"),
		"adults": inquiry.get("adults"), "children": inquiry.get("children"),
		"infants": inquiry.get("infants"),
	}}
	conn = cmsg._connection(facts.property)
	listed = cmsg.platform_room_types(conn, str(inquiry.get("channel") or "")) if conn else None
	if listed is not None:
		out["platform_room_types"] = listed
	return out


def _open_requests(reservation: str | None) -> list:
	"""The booking's requests of the assistant's the desk has not finished."""
	if not reservation:
		return []
	return frappe.get_all("Service Ticket", filters={
		"reservation": reservation, "source": "AI Agent", "status": ("in", ("Open", "In Progress"))},
		fields=["name", "subject"], order_by="creation desc", limit=20)


def _guest_audio(facts, message_id) -> frappe._dict:
	"""A voice note the guest of this conversation sent, or 404."""
	row = None
	if facts.channel == "whatsapp":
		row = frappe.db.get_value("WhatsApp Message", str(message_id or ""),
		                          ["name", "property", "direction", "message_type", "from_number", "media_id",
		                           "creation", "meta_message_id"], as_dict=True)
	from kamra.whatsapp_changes import is_deleted
	if not row or row.property != facts.property or row.direction != "Inbound" \
			or row.message_type != "Audio" or row.from_number not in _forms(facts.conversation) \
			or is_deleted(row.property, row.from_number, row.direction, row.meta_message_id):
		frappe.throw(_("Audio not found."), frappe.DoesNotExistError)
	return row


@frappe.whitelist(methods=["GET"])
@require_perm(DT, "assistant_api")
def media(property: str, channel: str, conversation: str, message_id: str):
	"""A guest's voice note, as Meta has it (fetched now, never stored), for
	the assistant to transcribe: 403 another's conversation, 404 not a voice
	note of its guest, 410 Meta no longer keeps it, 413 over 16 MB, 502 Meta
	failing."""
	from kamra import whatsapp
	facts = _conversation(property, channel, conversation)
	row = _guest_audio(facts, message_id)
	if not row.media_id:
		frappe.throw(_("Audio not found."), frappe.DoesNotExistError)
	whatsapp._serve_media(row)


@frappe.whitelist(methods=["POST"])
@require_perm(DT, "assistant_api")
def transcript(property: str, channel: str, conversation: str, message_id: str, text: str,
               language: str = "") -> dict:
	"""Keep the assistant's transcript of a guest's voice note (replacing any
	earlier one): from then on `context` gives it as the message's text."""
	text = _text(text, 10000)
	language = str(language or "").strip()
	if language not in ("es", "pt", "en", ""):
		frappe.throw(_("Unknown language: {0}").format(language[:10]))
	facts = _conversation(property, channel, conversation)
	row = _guest_audio(facts, message_id)
	frappe.db.set_value("WhatsApp Message", row.name, {"transcript": text, "transcript_language": language},
	                    update_modified=False)
	return {"message_id": row.name}


def assistant_changes():
	from kamra import assistant_changes as changes
	return changes


@frappe.whitelist(methods=["POST"])
@require_perm(DT, "assistant_api")
def suggest(property: str, channel: str, conversation: str, text: str, meta=None,
            change_request: str = "", read_until: str = "") -> dict:
	"""Keep (or replace) the conversation's draft for the desk. Draft or
	Auto, and the conversation active; else 409. change_request (from
	assistant_changes.propose_change) rides on the draft: sending it runs
	the change, discarding it rejects it. read_until: the time (as `context`
	gave it) of the last guest message the draft answers; a later one is not
	answered by sending it as it is. Without it, the time of the draft."""
	text, meta = _text(text), _meta(meta)
	from kamra import channel_messages as cmsg
	read = cmsg._utc(read_until)
	# `context` gives whole seconds: that whole second was read
	read = read.replace(microsecond=999999) if read else cmsg._utc_now()
	facts = _conversation(property, channel, conversation)
	if mode_for(property, facts.provider) == "off":
		_conflict(_("The assistant is off for this conversation."))
	name = _ensure(property, facts.channel, facts.conversation, facts.provider, facts.reservation,
	               facts.get("guest"))
	row = frappe.db.get_value(DT, name, "*", as_dict=True, for_update=True)
	if effective_state(row) != "active":
		_conflict(_("The conversation is with the desk now."))
	draft_id = frappe.generate_hash(length=16)
	if change_request:
		assistant_changes().attach(property, facts, change_request, draft_id)
	# a new draft is another text, whole: the to-complete mark is Kamra's to put, not the caller's
	frappe.db.set_value(DT, name, {"draft_id": draft_id, "draft_text": text, "draft_meta": _unmarked(meta),
	                               "draft_at": now_datetime(), "draft_read_until": read,
	                               **_PENDING_CLEARED})
	return {"draft_id": draft_id}


@frappe.whitelist(methods=["POST"])
@require_perm(DT, "assistant_api")
@retry_lost_race
def send(property: str, channel: str, conversation: str, text: str, meta=None,
         idempotency_key: str = "", change_request: str = "") -> dict:
	"""Send the reply through the channel, marked as the assistant's. Only
	in Auto and with the conversation active (else 409); once per
	idempotency_key; 502 if the channel does not take it. With
	change_request the change runs first (it needs Auto too): if it no
	longer holds, 409 and nothing is sent; `change` says where it stands."""
	text, _meta_value = _text(text), _meta(meta)
	key = str(idempotency_key or "").strip()[:140]
	facts = _conversation(property, channel, conversation)
	name = _ensure(property, facts.channel, facts.conversation, facts.provider, facts.reservation,
	               facts.get("guest"))
	# the row lock serialises two sends of one conversation: the second sees the first's key
	row = frappe.db.get_value(DT, name, "*", as_dict=True, for_update=True)
	if key:
		done = _sent(row, key)
		if done is not None:
			return {"message_id": done, "duplicate": True}
	if mode_for(property, facts.provider) != "auto":
		_conflict(_("Only Auto mode sends without the desk."))
	if effective_state(row) != "active":
		_conflict(_("The conversation is with the desk now."))
	change = assistant_changes().execute(property, facts, change_request, by="assistant", auto=True) \
		if change_request else None
	message_id, _at = _deliver(facts, text)
	frappe.db.set_value(DT, name, {**_remember(row, message_id, key), **_DRAFT_CLEARED,
	                               **_PENDING_CLEARED})
	out = {"message_id": message_id, "duplicate": False}
	if change:
		out["change"] = change
	return out


def _reason_label(reason: str) -> str:
	return {
		"guest_asked": _("the guest asked for a person"),
		"topic": _("a topic for the desk"),
		"unsure": _("the assistant is not sure"),
		"media": _("the guest sent a file or a voice note"),
		"upset": _("the guest is upset"),
		"loop": _("the conversation is going in circles"),
		"guard": _("the reply did not pass the checks"),
		"safety": _("safety"),
		"self_service": _("a Booking.com request"),
		"other": _("other reason"),
		"missing_info": _("the assistant is missing information"),
	}.get(reason, reason)


def _route(channel: str, conversation: str) -> str:
	"""Where the bell opens the conversation: a WhatsApp number by its digits
	(Meta stores it without the +), the BSUID of a guest with no number as it is."""
	if channel == "ota":
		return f"/ota-messages?thread={conversation}"
	from kamra.whatsapp import is_bsuid
	if is_bsuid(conversation):
		return f"/whatsapp?number={conversation}"
	return f"/whatsapp?number={_digits(conversation)}"


def _bell_reference(facts_or_row, name: str) -> tuple[str, str]:
	from kamra import channel_messages as cmsg
	if facts_or_row.channel == "ota":
		return cmsg.DT, facts_or_row.conversation
	return DT, name


@frappe.whitelist(methods=["POST"])
@require_perm(DT, "assistant_api")
def escalate(property: str, channel: str, conversation: str, reason: str, summary: str = "") -> dict:
	"""Hand the conversation to the desk: it stays with the desk until they
	give it back (or 24 hours without a staff message), and the front-desk
	bell rings with the reason."""
	if reason not in REASONS:
		frappe.throw(_("Unknown reason: {0}").format(str(reason)[:40]))
	summary = str(summary or "").strip()
	if len(summary) > MAX_SUMMARY:
		frappe.throw(_("Too long: at most {0} characters.").format(MAX_SUMMARY))
	facts = _conversation(property, channel, conversation)
	name = _ensure(property, facts.channel, facts.conversation, facts.provider, facts.reservation,
	               facts.get("guest"))
	row = frappe.db.get_value(DT, name, "*", as_dict=True, for_update=True)
	if effective_state(row) == "paused" and not row.state_until:
		# the desk paused it from the inbox: it is theirs until they give it
		# back - a hand-over would end that pause on its own after 24 hours
		_conflict(_("The conversation is with the desk now."))
	values = {"state": "escalated", "state_until": None, "escalated_reason": reason,
	          "escalated_summary": summary or None, "escalated_at": now_datetime(), **_PENDING_CLEARED}
	if reason == "missing_info" and row.draft_id:
		# the draft stays "to complete" while it is the current one: giving the
		# conversation back, or its 24 hours, do not complete it (HR-414b)
		values["draft_meta"] = _marked_to_complete(row.draft_meta)
	frappe.db.set_value(DT, name, values)
	from kamra.notifications import record
	doctype, ref = _bell_reference(facts, name)
	record(property, "front-desk", _("Needs a person: {0}").format(_reason_label(reason)),
	       doctype=doctype, name=ref, route=_route(facts.channel, facts.conversation))
	return {"state": "escalated"}


@frappe.whitelist(methods=["POST"])
@require_perm(DT, "assistant_api")
def no_reply_needed(property: str, channel: str, conversation: str) -> dict:
	"""Booking.com only: the guest's last message needs no answer. In Auto it is
	marked here and on Booking.com. In Draft nothing leaves by itself: it is kept
	as the conversation's draft, without a text (`no_reply` in `detail`), for the
	desk to press ({"proposed": true})."""
	from kamra import channel_messages as cmsg
	from kamra.channels import channex
	facts = _conversation(property, channel, conversation)
	if facts.channel != "ota" or facts.provider != "BookingCom":
		_conflict(_("Only Booking.com conversations can be marked as not needing a reply."))
	mode = mode_for(property, facts.provider)
	if mode == "off":
		_conflict(_("The assistant is off for this conversation."))
	if mode != "auto":
		name = _ensure(property, facts.channel, facts.conversation, facts.provider, facts.reservation,
		               facts.get("guest"))
		row = frappe.db.get_value(DT, name, "*", as_dict=True, for_update=True)
		if effective_state(row) != "active":
			_conflict(_("The conversation is with the desk now."))
		frappe.db.set_value(DT, name, {"draft_id": frappe.generate_hash(length=16), "draft_text": "",
		                               "draft_meta": json.dumps({NO_REPLY_KEY: 1}), "draft_at": now_datetime(),
		                               "draft_read_until": cmsg._utc_now(), **_PENDING_CLEARED})
		return {"ok": True, "proposed": True}
	conn = cmsg._connection(property)
	try:
		if not conn:
			raise channex.ChannexError(0, "no Channex connection")
		channex.mark_no_reply_needed(conn, facts.conversation)
	except channex.ChannexError as exc:
		detail = getattr(exc, "detail", "") or type(exc).__name__
		frappe.throw(_("{0} did not accept the message: {1}").format("Booking.com", str(detail)[:200]),
		             AssistantChannelError)
	frappe.db.set_value(cmsg.DT, facts.conversation, "no_reply_needed", 1)
	messages_changed(property)
	name = row_name(property, facts.channel, facts.conversation)
	if frappe.db.exists(DT, name):
		frappe.db.set_value(DT, name, _PENDING_CLEARED)
	return {"ok": True}


@frappe.whitelist(methods=["POST"])
@require_perm(DT, "assistant_api")
def create_request(property: str, channel: str, conversation: str, subject: str,
                   detail: str = "") -> dict:
	"""A request for the desk (towels, a late arrival...): a Service Ticket.
	The same one, still open on this booking, is not opened twice."""
	subject = str(subject or "").strip()
	detail = str(detail or "").strip()
	if not subject:
		frappe.throw(_("Nothing to send."))
	if len(subject) > MAX_SUBJECT:
		frappe.throw(_("Too long: at most {0} characters.").format(MAX_SUBJECT))
	if len(detail) > MAX_DETAIL:
		frappe.throw(_("Too long: at most {0} characters.").format(MAX_DETAIL))
	facts = _conversation(property, channel, conversation)
	reservation = facts.reservation if _stay(property, facts.reservation) else None
	for r in _open_requests(reservation):
		if _same_text(r.subject.casefold(), subject.casefold()):
			return {"ticket": r.name}
	ticket = frappe.get_doc({
		"doctype": "Service Ticket", "property": property, "subject": subject,
		"description": detail or subject, "category": "Front Desk", "priority": "Medium",
		"reservation": reservation, "source": "AI Agent",
	}).insert(ignore_permissions=True)
	return {"ticket": ticket.name}


# ---------------------------------------------------------------------------
# The inbox (the desk; HR-385 draws it): permission reply_messages
# ---------------------------------------------------------------------------


@frappe.whitelist()
@require_perm(DT, "reply_messages")
def states(property: str, channel: str) -> dict:
	"""{conversation: {state, mode, has_draft, escalated_reason}} of the
	property's conversations the assistant has a row for."""
	channel = _channel(channel)
	rows = frappe.get_all(DT, filters={"property": property, "channel": channel},
	                      fields=["conversation", "provider", "state", "state_until", "escalated_at",
	                              "escalated_reason", "last_staff_reply_at", "draft_id"],
	                      order_by="modified desc", limit=1000)
	now = now_datetime()
	modes: dict[str, str] = {}
	out = {}
	for r in rows:
		if r.provider not in modes:
			modes[r.provider] = mode_for(property, r.provider)
		state = effective_state(r, now)
		out[r.conversation] = {"state": state, "mode": modes[r.provider], "has_draft": bool(r.draft_id),
		                       "escalated_reason": r.escalated_reason if state == "escalated" else None}
	return out


@frappe.whitelist()
@require_perm(DT, "reply_messages")
def detail(property: str, channel: str, conversation: str) -> dict:
	"""One conversation's state, mode, draft and the ids of the messages
	the assistant sent."""
	facts = _conversation(property, channel, conversation)
	row = _row(property, facts.channel, facts.conversation)
	state = effective_state(row)
	escalated = state == "escalated"
	return {
		"state": state, "mode": mode_for(property, facts.provider),
		"state_until": _iso_local(row.state_until) if row and state == "paused" else None,
		"escalated_reason": row.escalated_reason if row and escalated else None,
		"escalated_summary": row.escalated_summary if row and escalated else None,
		"draft": {"draft_id": row.draft_id, "text": row.draft_text, "at": _iso_local(row.draft_at),
		          "to_complete": _to_complete(row), "no_reply": _proposes_no_reply(row)}
		if row and row.draft_id else None,
		"assistant_message_ids": _json_list(row.assistant_messages) if row else [],
	}


# Kamra's own key in the assistant's draft_meta: the draft of a hand-over for missing information.
TO_COMPLETE_KEY = "kamra_to_complete"
# and the one of a draft without a text: the assistant proposes not to answer (no_reply_needed in Draft)
NO_REPLY_KEY = "kamra_no_reply"


def _proposes_no_reply(row) -> bool:
	return bool(row and row.draft_id) and not row.draft_text and _draft_marked(row.draft_meta, NO_REPLY_KEY)


def drop_no_reply_proposal(property: str, thread: str) -> None:
	"""The desk marked the thread as not needing a reply: the proposal is done."""
	row = _row(property, "ota", thread)
	if _proposes_no_reply(row):
		frappe.db.set_value(DT, row.name, _DRAFT_CLEARED)


def _marked_to_complete(meta) -> str:
	"""`draft_meta` with the to-complete mark: the assistant's note is kept
	(wrapped under "meta" when it is not a JSON object)."""
	try:
		note = json.loads(meta) if meta else {}
	except ValueError:
		note = meta
	if not isinstance(note, dict):
		note = {"meta": note}
	note[TO_COMPLETE_KEY] = 1
	return json.dumps(note, ensure_ascii=False, separators=(",", ":"), default=str)


def _unmarked(meta):
	if not _draft_marked(meta):
		return meta
	note = json.loads(meta)
	note.pop(TO_COMPLETE_KEY, None)
	return json.dumps(note, ensure_ascii=False, separators=(",", ":"), default=str) if note else None


def _draft_marked(meta, key: str = TO_COMPLETE_KEY) -> bool:
	try:
		note = json.loads(meta) if meta else None
	except ValueError:
		return False
	return isinstance(note, dict) and bool(note.get(key))


def _to_complete(row, now=None) -> bool:
	"""The draft of a hand-over for missing information: the assistant wrote
	what it knew and left the rest to the desk (`escalated_summary` says
	what is missing), so it may stop mid-sentence. It goes out only once
	the desk has edited it. The mark rides on the draft (`escalate` puts it
	there), so giving the conversation back or its 24 hours do not lift it;
	a new draft, sending or discarding it, do. A hand-over from before the
	mark still counts while it lasts."""
	if not (row and row.draft_id):
		return False
	return _draft_marked(row.get("draft_meta")) or (
		effective_state(row, now) == "escalated" and row.get("escalated_reason") == "missing_info")


def _same_text(a, b) -> bool:
	"""Equal but for spacing: a space added at the end is not completing it."""
	return " ".join(str(a or "").split()) == " ".join(str(b or "").split())


def _current_draft(property: str, channel: str, conversation: str, draft_id: str):
	facts = _conversation(property, channel, conversation)
	row = _row(property, facts.channel, facts.conversation, lock=True)
	if not row or not row.draft_id or row.draft_id != str(draft_id or ""):
		_conflict(_("That draft is no longer the current one."))
	return facts, row


@frappe.whitelist(methods=["POST"])
@require_perm(DT, "reply_messages")
@retry_lost_race
def send_draft(property: str, channel: str, conversation: str, draft_id: str, text: str,
               drop_change: int = 0) -> dict:
	"""Send the draft (as edited) through the channel like the reply box,
	marked as the assistant's; the draft goes. No pause: it is the
	assistant's reply, approved. Draft or Auto; 409 if draft_id is not the
	current one. A change the draft carries runs now (409 and nothing sent
	if it no longer holds; ChangeExpired if it expired); drop_change=1 sends
	the text and rejects it. The draft of a hand-over for missing
	information goes only edited (409 as it came: the guest would get a
	half-written reply)."""
	text = _text(text)
	facts, row = _current_draft(property, channel, conversation, draft_id)
	if mode_for(property, facts.provider) == "off":
		_conflict(_("The assistant is off for this conversation."))
	if _to_complete(row) and _same_text(text, row.draft_text):
		_conflict(_("Complete this draft before sending it: the assistant was missing information."))
	changes = assistant_changes()
	request = changes.drafted(property, facts, row.draft_id)
	change = None
	if request and cint(drop_change):
		changes.reject(request, "the desk sent the draft without it", frappe.session.user)
	elif request:
		changes.still_open(request)  # 409 ChangeExpired: the text would promise a link that never goes
		change = changes.execute(property, facts, request, by=frappe.session.user, auto=False)
	# as the assistant wrote it, it answers what the assistant had read; edited, what the desk had on screen
	from kamra.channel_messages import shown_until
	answers = get_datetime(row.draft_read_until) if row.draft_read_until and _same_text(text, row.draft_text) \
		else shown_until(facts.conversation) if facts.channel == "ota" else None
	message_id, at = _deliver(facts, text, answers)
	# a hand-over for missing information answered with the assistant's draft, completed
	answered = _staff_answer(row, source="kamra", at=at, text=text, now=now_datetime())
	frappe.db.set_value(DT, row.name, {**_remember(row, message_id), **_DRAFT_CLEARED,
	                                   **_PENDING_CLEARED, **answered})
	out = {"message_id": message_id, "sender": "property", "by": "assistant", "text": _as_sent(facts, text),
	       "at": _iso_local(at)}
	if change:
		out["change"] = change
	return out


@frappe.whitelist(methods=["POST"])
@require_perm(DT, "reply_messages")
def discard_draft(property: str, channel: str, conversation: str, draft_id: str) -> dict:
	facts, row = _current_draft(property, channel, conversation, draft_id)
	request = assistant_changes().drafted(property, facts, row.draft_id)
	if request:
		assistant_changes().reject(request, "the desk discarded the draft", frappe.session.user)
	frappe.db.set_value(DT, row.name, _DRAFT_CLEARED)
	return {"ok": True}


@frappe.whitelist(methods=["POST"])
@require_perm(DT, "reply_messages")
def pause(property: str, channel: str, conversation: str) -> dict:
	"""Keep the assistant out of this conversation until it is given back."""
	facts = _conversation(property, channel, conversation)
	name = _ensure(property, facts.channel, facts.conversation, facts.provider, facts.reservation,
	               facts.get("guest"))
	frappe.db.set_value(DT, name, {"state": "paused", "state_until": None, **_PENDING_CLEARED})
	return {"state": "paused"}


@frappe.whitelist(methods=["POST"])
@require_perm(DT, "reply_messages")
def resume(property: str, channel: str, conversation: str) -> dict:
	"""Give the conversation back to the assistant, and tell it of the guest
	message that is waiting: it came while the assistant was out, and no other
	notice would come until the guest wrote again (HR-453)."""
	facts = _conversation(property, channel, conversation)
	name = _ensure(property, facts.channel, facts.conversation, facts.provider, facts.reservation,
	               facts.get("guest"))
	frappe.db.set_value(DT, name, {"state": "active", "state_until": None, "escalated_reason": None,
	                               "escalated_summary": None, "escalated_at": None})
	_tell_waiting(facts, name)
	return {"state": "active"}


def _tell_waiting(facts, name: str) -> None:
	"""on_guest_message for the guest messages of this conversation with no
	answer yet, as one notice: there is none if nobody waits or the draft on
	screen already answers them."""
	from kamra import channel_messages as cmsg
	if mode_for(facts.property, facts.provider) == "off":
		return
	row = frappe.db.get_value(DT, name, ["draft_id", "draft_read_until", "assistant_messages"], as_dict=True)
	if facts.channel == "ota":
		if not cmsg._unanswered(facts.thread):
			return
		count, at = cint(facts.thread.message_count), facts.thread.notified_guest_at
		conn = cmsg._connection(facts.property)
		try:
			items = cmsg.read_thread(conn, facts.conversation, limit=OTA_MESSAGES) if conn else []
		except Exception:
			items = []  # the assistant reads the thread itself, and tries again if Channex fails
		seen = _sort_out_thread(facts, items, set(_json_list(row.assistant_messages)))
		if items and not seen.waiting:
			return  # answered from outside a moment ago
		at = seen.guest_at or (get_datetime(at) if at else cmsg._utc_now())
		kinds = [ota_kind(m["text"], m["attachments"]) for m in items if m["sender"] == "guest"
		         and cmsg._utc(m["inserted_at"]) and (not seen.answered or cmsg._utc(m["inserted_at"]) > seen.answered)]
	else:
		rows = [r for r in _wa_rows(facts, ["direction", "message_type", "creation", "answered"], WA_MESSAGES)
		        if r.direction == "Inbound" and not cint(r.answered)]
		if not rows:
			return
		count, at = len(rows), cmsg._local_to_utc(rows[-1].creation)
		kinds = ["text" if r.message_type == "Edit" else whatsapp_kind(r.message_type) for r in rows]
	if row.draft_id and row.draft_read_until and get_datetime(row.draft_read_until) >= at:
		return
	on_guest_message(
		facts.property, facts.channel, facts.conversation, provider=facts.provider,
		reservation=facts.reservation, message_count=count,
		message_type=next((k for k in kinds if k not in ("text", "audio")), kinds[-1] if kinds else "text"),
		occurred_at=_utc(at.replace(tzinfo=timezone.utc)),
		# its own id: the assistant may have had this message's notice before the pause
		event_id=f"resume:{name}:{frappe.generate_hash(length=10)}", guest=facts.get("guest"))


# ---------------------------------------------------------------------------
# Scheduler and privacy
# ---------------------------------------------------------------------------


def watch_pending() -> None:
	"""Every minute: a conversation in Auto whose guest message the
	assistant has not acted on in 5 minutes rings the front-desk bell, once."""
	cutoff = add_to_date(now_datetime(), minutes=-PENDING_MINUTES)
	# "is set": a date filter takes an empty one for the oldest, and every conversation nobody
	# waits in rang after each of the desk's own actions (HR-453)
	rows = frappe.get_all(DT, filters=[["pending_since", "is", "set"], ["pending_since", "<=", cutoff],
	                                   ["pending_rung", "=", 0]],
	                      fields=["name", "property", "channel", "conversation", "provider", "reservation"],
	                      limit=200)
	for r in rows:
		frappe.db.set_value(DT, r.name, "pending_rung", 1, update_modified=False)
		ring_guest_message(r.property, r.channel, r.conversation, r.provider, r.reservation)
	if rows:
		frappe.db.commit()  # nosemgrep: frappe-manual-commit -- scheduler: the bell rings once


_TEXT_CLEARED = {**_DRAFT_CLEARED, "escalated_summary": None}


def prune() -> None:
	"""Daily: drafts and hand-over summaries older than the property's
	message retention (90 days if not set) are cleared."""
	now = now_datetime()
	days = {p.name: cint(p.message_retention_days) or RETENTION_DAYS
	        for p in frappe.get_all("Property", fields=["name", "message_retention_days"])}
	for prop in frappe.get_all(DT, pluck="property", distinct=True):
		cutoff = add_to_date(now, days=-days.get(prop, RETENTION_DAYS))
		for name in frappe.get_all(DT, pluck="name", filters={"property": prop, "draft_at": ("<", cutoff)}):
			frappe.db.set_value(DT, name, _DRAFT_CLEARED, update_modified=False)
		for name in frappe.get_all(DT, pluck="name", filters={
				"property": prop, "escalated_at": ("<", cutoff), "escalated_summary": ("is", "set")}):
			frappe.db.set_value(DT, name, "escalated_summary", None, update_modified=False)
	for prop in frappe.get_all(assistant_changes().DT, pluck="property", distinct=True):
		assistant_changes().prune(prop, add_to_date(now, days=-days.get(prop, RETENTION_DAYS)))
	frappe.db.commit()  # nosemgrep: frappe-manual-commit -- scheduler: persist the nightly clean-up


def on_action_log(doc, method=None) -> None:
	"""Agent Action Log after_insert: privacy.erase_guest ends with an
	`erase_guest` row. That guest's conversations - by their guest, or their
	reservations' - lose their drafts and hand-over summaries; a WhatsApp
	one is deleted, since it holds the guest's number. By guest, not by
	number: erase_guest has already emptied the numbers of their messages."""
	if doc.get("action_type") != "erase_guest" or doc.get("reference_doctype") != "Guest":
		return
	guest = doc.get("reference_name")
	if not guest:
		return
	try:
		rows = frappe.get_all(DT, filters={"guest": guest}, fields=["name", "channel"])
		reservations = frappe.get_all("Reservation", filters={"guest": guest}, pluck="name")
		if reservations:
			rows += frappe.get_all(DT, filters={"reservation": ("in", reservations)},
			                       fields=["name", "channel"])
		gone = {r.name for r in rows if r.channel == "whatsapp"}
		numbers = frappe.get_all(DT, filters={"name": ("in", list(gone))}, pluck="conversation") if gone else []
		assistant_changes().erase(reservations, numbers)
		if gone:
			frappe.db.delete(DT, {"name": ("in", list(gone))})
		for name in {r.name for r in rows} - gone:
			frappe.db.set_value(DT, name, _TEXT_CLEARED, update_modified=False)
	except Exception as exc:
		# ids only, no trace: the guest is being erased
		frappe.log_error(title="Assistant Conversation: erase clean-up failed",
		                 message=f"{type(exc).__name__} guest={guest}")
