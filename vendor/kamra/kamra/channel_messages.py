"""Guest messages from the OTAs, read and answered from the desk.

Channex brings the guest conversations of Booking.com, Expedia and Airbnb
through one messages API (it needs Channex's messages application on the
property; without it every call answers 403). Kamra keeps an index only -
Channel Message Thread: ids, counts, who spoke last, the reservation, the
guest's name as the platform gives it - and
reads the messages themselves live from Channex when the desk opens a
conversation, so there is no second copy of what guests write.

The index is refreshed by Channex's `message` webhook (a signal, queued like
the booking feed) and by a pull every minute. A new guest message rings the
front-desk bell once; the first pass of a connection fills the index quietly.
Channex's message_count is not a message counter: it also rises with no new
message (a Booking.com "no reply needed" mark, among others), so a new guest
message is told by the time of the list's last message (HR-428).

A guest message is answered by a person, or by the assistant, not by whatever
comes after it (HR-453): platforms post automatic messages in the hotel's name
the same second, and a guest writes again while the desk is sending. So when
the list's last message is not the guest's, the thread is read, and the index
keeps answered_guest_at: the guest messages up to then are answered.
"""

from __future__ import annotations

import json
import mimetypes
import re
from contextlib import suppress
from datetime import date, datetime, timedelta, timezone

import frappe
from frappe import _
from frappe.utils import cint, get_datetime, getdate, now_datetime, nowdate
from redis.exceptions import RedisError

from kamra import chat_images
from kamra.authz import require_perm
from kamra.lost_race import once, retry_lost_race
from kamra.panel_language import kept_language
from kamra.realtime import messages_changed

DT = "Channel Message Thread"
JOB = "ota-msgs::{connection}"
MAX_PAGES = 5
PREVIEW_CHARS = 140
SENDERS = ("guest", "property", "system")
_OFF = "kamra:ota_msgs_off:{connection}"
_LIVE = "kamra:ota_msgs_live:{connection}"
_LIVE_WAIT = 10  # seconds a list waits for the previews another one is asking for
_ERROR = "kamra:ota_msgs_error:{connection}"
# the Airbnb listings Channex maps to the hotel, per connection and channel (HR-409)
_LISTINGS = "kamra:channex_airbnb_listings:{connection}:{channel}"
LISTINGS_TTL = 600
# the newest message `thread` showed each user: what their reply answers (HR-453)
_SHOWN = "kamra:ota_msgs_shown:{thread}:{user}"
SHOWN_TTL = 12 * 3600
# where the files of a thread are ({message: [path, ...]}): each photo of a conversation is its own request
_FILES = "kamra:ota_msgs_files:{thread}"
FILES_TTL = 600
# nobody reads a message and answers it faster: a hotel message this close to the guest's is no answer to it
ANSWER_GAP = timedelta(seconds=10)
# threads indexed before answered_guest_at, read once each, so many per pass
RECHECKS_PER_PASS = 10
# such a thread with no booking counts as open while its guest wrote in these days
RECHECK_DAYS = 30
INQUIRY_TRIES = 3  # failed live feed reads of an Airbnb inquiry before giving up (HR-475)
READ_MESSAGES = 100
_SCOPE = {"thread": DT}
# what a browser may show from Kamra's own origin: raster images; anything
# else a guest sends is handed over as a download
_INLINE = {"image/jpeg": ".jpg", "image/png": ".png", "image/gif": ".gif", "image/webp": ".webp"}
_FIELDS = ["name", "provider", "reservation", "channex_booking_id", "message_count",
           "last_message_at", "last_sender", "is_closed", "no_reply_needed", "notified_guest_at",
           "answered_guest_at", "airbnb_inquiry", "guest_name"]


def platform(provider: str | None) -> str:
	"""Booking.com, Expedia or Airbnb: the name staff know."""
	from kamra.channels.channex import MESSAGE_PROVIDERS
	return MESSAGE_PROVIDERS.get(provider or "") or provider or "OTA"


def outgoing(property: str, provider: str | None, reservation: str | None, text: str) -> str:
	"""The text as it goes to the guest on that platform: an installed app may
	rewrite what the platform would garble (hook kamra_platform_message_text:
	method(property, provider, reservation, text), None to leave it). What is
	sent is what Channex files and Kamra shows."""
	for method in frappe.get_hooks("kamra_platform_message_text") or []:
		text = frappe.get_attr(method)(property, provider, reservation, text) or text
	return text


def _local(value) -> datetime | None:
	"""A Channex timestamp (UTC, ISO 8601) in the hotel's time, naive."""
	from frappe.utils.data import convert_utc_to_system_timezone
	if not value:
		return None
	try:
		stamp = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
	except ValueError:
		return None
	return convert_utc_to_system_timezone(stamp).replace(tzinfo=None)


def _latest(*values) -> datetime | None:
	stamps = [s for s in (_local(v) for v in values) if s]
	return max(stamps) if stamps else None


def _utc(value) -> datetime | None:
	"""A Channex timestamp as naive UTC, to the microsecond (a naive one is
	already UTC): the thread's notified_guest_at, compared without the hotel's
	clock changes."""
	if not value:
		return None
	try:
		stamp = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
	except ValueError:
		return None
	return stamp.astimezone(timezone.utc).replace(tzinfo=None) if stamp.tzinfo else stamp


def _utc_now() -> datetime:
	return datetime.now(timezone.utc).replace(tzinfo=None)


def _local_to_utc(value) -> datetime | None:
	"""A Kamra datetime (the site's time, naive) as naive UTC."""
	if not value:
		return None
	from zoneinfo import ZoneInfo

	from frappe.utils import get_system_timezone
	stamp = get_datetime(value).replace(tzinfo=ZoneInfo(get_system_timezone()))
	return stamp.astimezone(timezone.utc).replace(tzinfo=None)


def _unanswered(row) -> bool:
	"""Does the guest wait for the hotel in this thread? By who spoke last
	until a hotel message has been read or sent here (answered_guest_at)."""
	if cint(row.no_reply_needed):
		return False
	if not row.answered_guest_at:
		return row.last_sender == "guest"
	return bool(row.notified_guest_at) and \
		get_datetime(row.notified_guest_at) > get_datetime(row.answered_guest_at)


def _listed(property: str, fields: list[str]) -> list:
	"""The property's conversations the desk lists: the latest 500."""
	return frappe.get_all(DT, filters={"property": property}, fields=fields,
	                      order_by="last_message_at desc", limit=500)


def count_unanswered(property: str) -> int:
	"""How many of the desk's list (`threads`) wait for an answer, without
	asking Channex: none while that list is empty, with no connection or
	without Channex's messages app (what the last pass or list found)."""
	conn = _connection_name(property)
	if not conn or frappe.cache.get_value(_OFF.format(connection=conn)) == "messaging_off":
		return 0
	return sum(map(_unanswered, _listed(property, [
		"no_reply_needed", "last_sender", "notified_guest_at", "answered_guest_at"])))


def sort_out(items: list[dict], *, answered=None, since=None, mine=()) -> frappe._dict:
	"""A thread's messages (read_thread) told apart (HR-453). `answered`: the
	guest messages up to then were already answered; `since`: the hotel's
	messages up to then are already in `answered`; `mine`: the ids of the
	assistant's own. All in naive UTC. Gives
	- guest: the guest's latest message, and guest_at, its time;
	- answered: up to when the guest is answered. A hotel message answers what
	  the guest had written ANSWER_GAP before it, not what crossed it;
	- waiting: the guest's latest message is later than that;
	- staff_at: the latest reply by a person, not the assistant's;
	- automatic: the ids of the hotel's messages that answer nothing and come
	  with one of the guest's: the platform's own, or an auto-reply."""
	timed = [(at, m) for at, m in ((_utc(m["inserted_at"]), m) for m in items) if at]
	guests = [(at, m) for at, m in timed if m["sender"] == "guest"]
	out = frappe._dict(guest=None, guest_at=None, answered=answered, waiting=False, staff_at=None,
	                   automatic=set())
	if guests:
		out.guest_at, out.guest = max(guests, key=lambda g: g[0])
	upto = None
	for at, m in sorted(((at, m) for at, m in timed if m["sender"] == "property"), key=lambda p: p[0]):
		reach = at - ANSWER_GAP
		answers = any(g <= reach and (not upto or g > upto) for g, _m in guests)
		upto = reach
		if m["id"] not in mine and not answers and any(abs(g - at) < ANSWER_GAP for g, _m in guests):
			out.automatic.add(m["id"])
			continue
		if since and at <= since:
			continue
		out.answered = max(out.answered or reach, reach)
		if m["id"] not in mine:
			out.staff_at = at
	out.waiting = bool(out.guest_at and (not out.answered or out.guest_at > out.answered))
	return out


def sent_values(thread: str, created: dict, answers=None) -> dict:
	"""The index after a message sent from Kamra: one message more, already
	told of (the next pass does not take it for a reply from outside), and up
	to when it answers the guest: `answers` (naive UTC) if known, else
	ANSWER_GAP before it."""
	row = frappe.db.get_value(DT, thread, ["message_count", "answered_guest_at"], as_dict=True) or frappe._dict()
	count = cint(row.message_count) + 1
	reach = answers or (_utc(created.get("inserted_at")) or _utc_now()) - ANSWER_GAP
	if row.answered_guest_at:
		reach = max(reach, get_datetime(row.answered_guest_at))
	return {"last_sender": "property", "message_count": count, "notified_count": count,
	        "no_reply_needed": 0, "answered_guest_at": reach,
	        "last_message_at": _local(created.get("inserted_at")) or now_datetime()}


def shown_until(thread: str) -> datetime | None:
	"""The newest message of the thread this user has had on screen (naive UTC)."""
	value = frappe.cache.get_value(_SHOWN.format(thread=thread, user=frappe.session.user))
	return _utc(value) if value else None


def _new_guest_message(existing, last: dict, count: int, notified: int) -> bool:
	"""HR-428: is the list's last message (the guest's) one the bell has not
	told of yet? Only when it is newer than the guest message last told of:
	message_count rises with no new message too (Booking.com's "no reply
	needed", which the assistant marks, raised it 60 times in a row on one
	thread), and that rise is no message. A thread indexed before HR-428 has
	no notified_guest_at: its last_message_at (when the list's last message
	was, at the previous pass) stands in, so its old message does not ring
	and the first one after it does. Without a time from Channex, the count,
	as before."""
	if not existing:
		return True
	at = _utc(last.get("inserted_at"))
	if not at:
		return count > notified
	if existing.notified_guest_at:
		return at > get_datetime(existing.notified_guest_at)
	if existing.last_message_at:
		return _local(last.get("inserted_at")) > get_datetime(existing.last_message_at)
	return count > notified


# ---------------------------------------------------------------------------
# Reservation link: Channex's booking UUID -> the revision the feed applied
# ---------------------------------------------------------------------------


def _reservations_in(results: str | None) -> list[str]:
	"""The reservations a Channel Booking Revision's results name, in order."""
	text = results or ""
	try:
		data = json.loads(text or "[]")
	except ValueError:
		# results is cut at 2000 characters: read the names that survived
		return [s for s in re.findall(r'"([^"\\]+)"', text)
		        if s not in ("result", "reservation", "reservations")]
	out = []
	for row in data if isinstance(data, list) else []:
		if not isinstance(row, dict):
			continue
		for key in ("reservation", "reservations"):
			value = row.get(key)
			out += [str(v) for v in (value if isinstance(value, list) else [value]) if v]
	return out


def _reservation_for(connection: str, booking_id: str) -> str | None:
	"""The reservation the feed made for this Channex booking, or None while
	its revision is not applied yet (the next pass tries again)."""
	if not booking_id:
		return None
	for results in frappe.get_all("Channel Booking Revision", filters={
			"connection": connection, "booking_id": booking_id,
			"status": ("in", ("Applied", "Acked"))},
			pluck="results", order_by="creation desc"):
		for name in _reservations_in(results):
			if frappe.db.exists("Reservation", name):
				return name
	return None


# ---------------------------------------------------------------------------
# The index: webhook + cron -> pull_messages
# ---------------------------------------------------------------------------


def enqueue_messages_pull(connection: str) -> None:
	"""One pull per connection at a time: the webhook and the cron share it."""
	frappe.enqueue("kamra.channel_messages.pull_messages", queue="short",
	               connection=connection, job_id=JOB.format(connection=connection),
	               deduplicate=True)


def enqueue_message_pulls() -> None:
	"""Every minute: a pull for each active Channex connection (catches a
	webhook that never came)."""
	for name in frappe.get_all("Channel Manager Connection",
	                           filters={"provider": "Channex", "active": 1}, pluck="name"):
		enqueue_messages_pull(name)


def _pause(connection: str, reason: str, seconds: int) -> None:
	frappe.cache.set_value(_OFF.format(connection=connection), reason,
	                       expires_in_sec=max(1, int(seconds)))


def _log_error(conn, exc: Exception, thread: str | None = None) -> None:
	"""One Error Log an hour per connection, with ids only: never the
	thread's title, a message or its attachments."""
	key = _ERROR.format(connection=conn.name)
	if frappe.cache.get_value(key):
		return
	frappe.cache.set_value(key, 1, expires_in_sec=3600)
	status = getattr(exc, "status", "")
	frappe.log_error(title=f"Channex messages {conn.name}",
	                 message=f"{type(exc).__name__} status={status} thread={thread or ''} "
	                         f"property={conn.external_property_id}")


def _unknown_guest(provider: str | None, inquiry: bool = False) -> str:
	"""The name of a thread without a stay: an Airbnb inquiry is not a guest
	yet (HR-409), so it reads "Via Airbnb"."""
	if inquiry:
		return _("Via {0}").format(platform(provider))
	return _("Guest from {0}").format(platform(provider))


def _title_name(title) -> str:
	"""The guest's name in a Channex thread's title: the name alone, or "Inquiry
	from <name>" (Airbnb); "" when it has none."""
	name = re.sub(r"^inquiry from\b", "", " ".join(str(title or "").split()), flags=re.IGNORECASE)
	return name.strip()[:140].rstrip()  # what a Data field holds


def _guest_name(reservation: str | None, provider: str | None, inquiry: bool = False,
                thread_name: str | None = None) -> str:
	"""The booking's guest; with none, the name the platform gave the thread."""
	name = frappe.db.get_value("Reservation", reservation, "guest_name") if reservation else None
	return name or thread_name or _unknown_guest(provider, inquiry)


def _bell_guest(reservation: str | None, provider: str | None, inquiry: bool = False,
                thread_name: str | None = None) -> str:
	"""Who the front-desk bell names (HR-412): an Airbnb inquiry is not a guest
	yet, so its bell says it has no booking, after the name when there is one."""
	if inquiry and not reservation:
		return " · ".join(filter(None, [thread_name, _("Inquiry, not booked yet")]))
	return _guest_name(reservation, provider, inquiry, thread_name)


def bell_guest_of(thread: str, reservation: str | None, provider: str | None) -> str:
	"""_bell_guest of a thread already in the index."""
	row = frappe.db.get_value(DT, thread, ["channex_booking_id", "guest_name"], as_dict=True) or frappe._dict()
	return _bell_guest(reservation, provider, provider == "AirBNB" and not row.channex_booking_id, row.guest_name)


def _hotel_listings(conn, channel_id: str) -> dict[str, str] | None:
	"""The Airbnb listings Channex maps to this hotel on that channel,
	{listing_id: rate_plan_id}, cached LISTINGS_TTL s; None when Channex
	could not say (an error, a 429, an odd answer). Never logs, never pauses
	the pull, never raises: the ids of a host's own threads must not reach a
	log. A cached list (the ids only, before HR-475) is asked for again."""
	try:
		from kamra.channels import channex
		key = _LISTINGS.format(connection=conn.name, channel=channel_id)
		cached = frappe.cache.get_value(key)
		if isinstance(cached, dict):
			return {str(k): str(v) for k, v in cached.items()}
		listings = channex.fetch_channel_listings(conn, channel_id)
		frappe.cache.set_value(key, dict(listings), expires_in_sec=LISTINGS_TTL)
		return dict(listings)
	except Exception:
		return None  # not this pass: the next one asks again


def _airbnb_hotel_thread(conn, item: dict, booking_id: str, existing) -> bool:
	"""An Airbnb thread is the hotel's only when shown positively (HR-382,
	HR-409): (a) it already has this property's row, (b) its booking is one
	of the hotel's reservations, or (c) its listing is one Channex maps to
	the hotel. Anything else, a host's own listing included, is False.
	Never raises and never logs (pull_messages would log the thread id)."""
	try:
		from kamra.channels import channex
		if existing and existing.property == conn.property:
			return True
		if booking_id and _reservation_for(conn.name, booking_id):
			return True
		meta = (item.get("attributes") or {}).get("meta")
		lid = str((meta.get("listing_id") if isinstance(meta, dict) else "") or "")
		channel = channex._related_id(item, "channel")
		if not lid or not channel:
			return False
		return lid in (_hotel_listings(conn, channel) or {})
	except Exception:
		return False


def _mapped_room_type(conn, field: str, value: str | None) -> str | None:
	"""The one room type this connection maps `field` (external_room_id or
	external_rate_id) == value to; None when none or more than one."""
	if not value:
		return None
	found = set(frappe.get_all("Channel Room Mapping",
	                           filters={"connection": conn.name, field: str(value)}, pluck="room_type"))
	return found.pop() if len(found) == 1 else None


def inquiry_of(raw) -> dict | None:
	"""The stored airbnb_inquiry, read; None when empty or not a JSON object."""
	try:
		value = json.loads(raw) if raw else None
	except (TypeError, ValueError):
		return None
	return value if isinstance(value, dict) else None


def _inquiry_values(conn, item: dict, existing) -> str | None:
	"""The airbnb_inquiry of an Airbnb thread with no booking (HR-475): the
	listing it is written from, that listing's room type and what the guest
	picked on Airbnb (dates and guests, from Channex's live feed; nothing
	else of it). None when there is nothing new to store: not an inquiry on
	one of the hotel's listings, already read for this listing, or given up
	on. When the live feed cannot be read it stores what it has with "read":
	false and the failed "tries"; the next pass tries again, INQUIRY_TRIES
	times at most (the Channex account is the one that pushes rates and
	availability). A 429 stops the pass, as for the messages; anything else
	never raises, never logs, never pauses."""
	from kamra.channels import channex
	try:
		attrs = item.get("attributes") or {}
		if str(attrs.get("provider") or "") != "AirBNB" or channex._related_id(item, "booking"):
			return None
		meta = attrs.get("meta") if isinstance(attrs.get("meta"), dict) else {}
		lid = str(meta.get("listing_id") or "")
		channel = channex._related_id(item, "channel")
		if not lid or not channel:
			return None
		known = inquiry_of(existing.get("airbnb_inquiry")) if existing else None
		same = known if known and known.get("listing_id") == lid else None
		tries = cint(same.get("tries")) if same else 0
		if same and (same.get("read") is True or tries >= INQUIRY_TRIES):
			return None
		rate = (_hotel_listings(conn, channel) or {}).get(lid)
		if not rate:
			return None
		bd, read = {}, False
		try:
			payload = channex.fetch_live_feed_event(conn, meta.get("reservation_live_feed_event_id"))
			details = payload.get("booking_details")
			if str(payload.get("message_thread_id") or "") == str(item.get("id") or "") \
					and isinstance(details, dict):
				bd, read = details, True
		except channex.ChannexRateLimited:
			raise
		except Exception:
			pass  # an error, another thread's event, no event id: a failed try
		room_type = _mapped_room_type(conn, "external_room_id", bd.get("room_type_id")) \
			or _mapped_room_type(conn, "external_rate_id", rate)
		value = {
			"listing_id": lid, "channel": channel, "room_type": room_type,
			"check_in": bd.get("checkin_date"), "check_out": bd.get("checkout_date"),
			"adults": bd.get("number_of_adults"), "children": bd.get("number_of_children"),
			"infants": bd.get("number_of_infants"), "read": read}
		if not read:
			value["tries"] = tries + 1
		return json.dumps(value, sort_keys=True)
	except channex.ChannexRateLimited:
		raise  # the whole pass stops (pull_messages pauses it)
	except Exception:
		return None


def platform_room_types(conn, channel_id: str) -> list[dict] | None:
	"""The room types the hotel has listed on that Airbnb channel, cheapest
	first: [{room_type, room_type_name, url}], only active room types of the
	property whose listing maps (by its rate plan) to exactly one of them.
	None when Channex could not say."""
	listings = _hotel_listings(conn, channel_id)
	if listings is None:
		return None
	urls = {}
	for lid, rate in listings.items():
		if not lid.isdigit():
			continue
		room_type = _mapped_room_type(conn, "external_rate_id", rate)
		if room_type and room_type not in urls:
			urls[room_type] = f"https://www.airbnb.com/rooms/{lid}"
	if not urls:
		return []
	rows = frappe.get_all("Room Type", filters={"name": ("in", list(urls)), "property": conn.property,
	                                            "disabled": 0},
	                      fields=["name", "room_type_name", "base_price"])
	rows.sort(key=lambda r: (float(r.base_price or 0), r.room_type_name or "", r.name))
	return [{"room_type": r.name, "room_type_name": r.room_type_name, "url": urls[r.name]} for r in rows]


def _stay_is_over(reservation: str | None, guest_at: datetime) -> bool:
	"""A thread nobody needs to look back at: its stay ended or fell through,
	or, with no booking, the guest wrote more than RECHECK_DAYS ago."""
	stay = frappe.db.get_value("Reservation", reservation, ["status", "check_out_date"], as_dict=True) \
		if reservation else None
	if not stay:
		return guest_at < _utc_now() - timedelta(days=RECHECK_DAYS)
	return stay.status in ("Cancelled", "No Show", "Checked Out") or \
		bool(stay.check_out_date and getdate(stay.check_out_date) < getdate(nowdate()))


def _read_for_index(conn, thread: str, last: dict) -> list[dict]:
	"""The thread's messages, with the list's last one even if the read did
	not bring it. Channex's errors propagate."""
	items = read_thread(conn, thread, limit=READ_MESSAGES)
	at = _utc(last.get("inserted_at"))
	if at and not any(m["sender"] == last.get("sender") and _utc(m["inserted_at"]) == at for m in items):
		items.append({"id": str(last.get("id") or ""), "sender": last.get("sender"),
		              "text": str(last.get("message") or ""), "inserted_at": last.get("inserted_at"),
		              "attachments": list(last.get("attachments") or [])})
	return items


def _sync_thread(conn, item: dict, quiet: bool, rechecks: list | None = None) -> bool:
	"""Upsert one thread of Channex's list into the index; True when it rang
	the bell (a new guest message, outside the quiet first pass). `rechecks`
	collects the threads read only because they were indexed before
	answered_guest_at: RECHECKS_PER_PASS at most."""
	from kamra import assistant_conversations as ac
	from kamra.channels import channex
	tid = str(item.get("id") or "")
	try:
		channex._thread_path(tid)
	except ValueError:
		return False
	attrs = item.get("attributes") or {}
	last = attrs.get("last_message") if isinstance(attrs.get("last_message"), dict) else {}
	sender = last.get("sender") if last.get("sender") in SENDERS else ""
	count = cint(attrs.get("message_count"))
	booking_id = channex._related_id(item, "booking")
	provider = str(attrs.get("provider") or "")
	existing = frappe.db.get_value(DT, tid, _FIELDS + ["property", "notified_count"], as_dict=True)
	if provider == "AirBNB" and not _airbnb_hotel_thread(conn, item, booking_id, existing):
		return False  # not positively the hotel's (a host's own listing): never indexed
	if existing and existing.property != conn.property:
		return False  # another hotel's thread id: never moved across properties
	inquiry = _inquiry_values(conn, item, existing)
	# a title without a name never clears the one it had
	thread_name = _title_name(attrs.get("title")) or (existing.guest_name if existing else None)

	reservation = existing.reservation if existing else None
	if booking_id and (not reservation or booking_id != existing.channex_booking_id):
		reservation = _reservation_for(conn.name, booking_id) or reservation
	notified = cint(existing.notified_count) if existing else 0
	no_reply = cint(existing.no_reply_needed) if existing else 0
	# the guest message told of last (or seen in the quiet pass): it never goes back
	told_at = get_datetime(existing.notified_guest_at) if existing and existing.notified_guest_at else None
	answered = get_datetime(existing.answered_guest_at) if existing and existing.answered_guest_at else None
	before = _local_to_utc(existing.last_message_at) if existing else None  # the last message of the previous pass
	last_message_at = _latest(attrs.get("last_message_received_at"), last.get("inserted_at"))
	guest_at = staff_at = guest_message = None  # guest_message: the one to tell of
	if sender == "guest":
		guest_at = _utc(last.get("inserted_at"))
		if _new_guest_message(existing, last, count, notified):
			no_reply = 0  # the guest wrote again
			guest_message = last
			guest_at = guest_at or _utc_now()  # Channex gave no time: it waits for an answer all the same
	elif sender and not quiet:
		# the last message is the hotel's or the platform's: is the guest answered, or did
		# that one only come with (or cross) theirs? The thread says (HR-453)
		grew = not existing or count > notified
		recheck = not grew and not answered and rechecks is not None and len(rechecks) < RECHECKS_PER_PASS
		if recheck:
			rechecks.append(tid)
		if grew or recheck:
			items = _read_for_index(conn, tid, last)
			last_message_at = _latest(attrs.get("last_message_received_at"),
			                          *(m["inserted_at"] for m in items))
			seen = sort_out(items, answered=answered, since=before if answered else None,
			                mine=ac.assistant_message_ids(conn.property, tid))
			guest_at = seen.guest_at
			if seen.staff_at and (not before or seen.staff_at > before):
				staff_at = seen.staff_at
			first_read = existing and not answered
			# a thread with nothing answered yet is marked as read, before its first message
			answered = seen.answered or min(
				(at for at in (_utc(m["inserted_at"]) for m in items) if at), default=_utc_now()) - ANSWER_GAP
			# read for the first time: what earlier passes saw is old news, it waits with no bell
			known = max((at for at in (told_at, before) if at), default=None) if first_read else told_at
			if guest_at and (not known or guest_at > known):
				no_reply = 0
				if seen.waiting:
					guest_message = {"message": seen.guest["text"], "attachments": seen.guest["attachments"],
					                 "inserted_at": seen.guest["inserted_at"]}
			elif first_read and seen.waiting and _stay_is_over(reservation, guest_at):
				answered = guest_at  # indexed long ago and over: it does not come back to the desk
	if guest_at and (not told_at or guest_at > told_at):
		told_at = guest_at
	values = {
		"connection": conn.name, "provider": provider,
		"channex_booking_id": booking_id, "reservation": reservation, "message_count": count,
		"last_message_at": last_message_at,
		"last_sender": sender, "is_closed": cint(bool(attrs.get("is_closed"))),
		"no_reply_needed": no_reply, "notified_count": count if quiet else max(notified, count),
		"notified_guest_at": told_at, "answered_guest_at": answered, "guest_name": thread_name,
	}
	if inquiry is not None:  # a pass without the listing (a booked thread's meta is null) never clears it
		values["airbnb_inquiry"] = inquiry
	if not existing:
		frappe.get_doc(dict(values, doctype=DT, thread_id=tid, property=conn.property)).insert(
			ignore_permissions=True)
	elif any(str(existing.get(k) or "") != str(v or "") for k, v in values.items()
	         if k in existing):
		frappe.db.set_value(DT, tid, values)
	if _unanswered(frappe._dict(values)) != bool(existing and _unanswered(existing)):
		messages_changed(conn.property)
	if quiet:
		return False
	if staff_at:
		# the hotel answered outside Kamra (the extranet, the Airbnb app): before telling of a
		# guest message that crossed it, so that one rings and the assistant stays out
		ac.staff_replied(conn.property, "ota", tid, source="external",
		                 at=_local(staff_at.isoformat() + "+00:00"))
	# the connected assistant hears of it (kamra.assistant_conversations); in
	# Auto it answers, and the bell waits for it (watch_pending, escalate)
	if not guest_message or not ac.ota_guest_message(conn.property, tid, provider, reservation, count,
	                                                 guest_message):
		return False
	from kamra.notifications import record
	with kept_language():
		record(conn.property, "front-desk",
		       _("New message from {0}: {1}").format(
		           platform(provider), _bell_guest(
		               reservation, provider, provider == "AirBNB" and not booking_id, thread_name)),
		       doctype=DT, name=tid, route=f"/ota-messages?thread={tid}")
	return True


def pull_messages(connection: str) -> dict:
	"""Worker (short queue): refresh the connection's thread index from
	Channex's thread list, every page up to MAX_PAGES. {"threads", "rang"};
	{"skipped": ...} while paused (no messages app: an hour; a 429: its
	Retry-After)."""
	from kamra.channels import channex
	conn = frappe.get_doc("Channel Manager Connection", connection)
	if conn.provider != "Channex" or not conn.active:
		return {"skipped": "inactive"}
	if not conn.external_property_id:
		return {"skipped": "no_property_id"}  # the account's threads, not this hotel's
	paused = frappe.cache.get_value(_OFF.format(connection=conn.name))
	if paused:
		return {"skipped": str(paused)}

	quiet = not frappe.db.exists(DT, {"connection": conn.name})
	out = {"threads": 0, "rang": 0}
	rechecks: list[str] = []
	try:
		for page in range(1, MAX_PAGES + 1):
			rows, meta = channex.fetch_message_threads(conn, page=page)
			for item in rows:
				frappe.db.savepoint("ota_thread")
				try:
					out["rang"] += _sync_thread(conn, item, quiet, rechecks)
					out["threads"] += 1
				except (channex.ChannexMessagingOff, channex.ChannexRateLimited):
					raise  # reading a thread: the whole pass stops, as for the list
				except Exception as exc:
					# nothing half-written: the next pass takes this thread again
					frappe.db.rollback(save_point="ota_thread")
					_log_error(conn, exc, str(item.get("id") or ""))
			limit = cint(meta.get("limit")) or channex.MESSAGE_PAGE_LIMIT
			if not rows or page * limit >= cint(meta.get("total")):
				break
	except channex.ChannexMessagingOff:
		_pause(conn.name, "messaging_off", 3600)
		out = {"skipped": "messaging_off"}
	except channex.ChannexRateLimited as exc:
		_pause(conn.name, "rate_limited", exc.retry_after)
		out = {"paused": exc.retry_after}
	except Exception as exc:
		_log_error(conn, exc)
	frappe.db.commit()  # nosemgrep: frappe-manual-commit -- background worker: the index pass commits once, at its end
	return out


# ---------------------------------------------------------------------------
# The desk
# ---------------------------------------------------------------------------


def _connection_name(property: str) -> str | None:
	return frappe.db.get_value("Channel Manager Connection",
	                           {"property": property, "provider": "Channex", "active": 1},
	                           "name", order_by="creation asc")


def _connection(property: str, required: bool = False):
	name = _connection_name(property)
	if not name and required:
		frappe.throw(_("This property has no active Channex connection."))
	return frappe.get_doc("Channel Manager Connection", name) if name else None


def _thread_row(property: str, thread: str):
	row = frappe.db.get_value(DT, thread, _FIELDS + ["property"], as_dict=True) if thread else None
	if not row or row.property != property:
		frappe.throw(_("Conversation not found."), frappe.DoesNotExistError)
	return row


def _is_admin() -> bool:
	return frappe.session.user == "Administrator" or bool(
		{"Hotel Admin", "System Manager"} & set(frappe.get_roles()))


IMAGE_ONLY = "\0image"  # the preview of a message that is only a photo: kept for everybody, said in each one's language


def _preview(item: dict) -> str:
	last = (item.get("attributes") or {}).get("last_message") or {}
	text = " ".join(str(last.get("message") or "").split()) if isinstance(last, dict) else ""
	if not text and isinstance(last, dict):
		files = [*(last.get("attachments") or []), *(last.get("pending_attachments") or [])]
		return IMAGE_ONLY if files and all(map(_maybe_image, files)) else ""
	return text if len(text) <= PREVIEW_CHARS else text[:PREVIEW_CHARS - 1].rstrip() + "…"


def _live(conn) -> dict:
	"""Page 1 of Channex's thread list, for the previews (never stored, kept
	20 s in the cache): {"off": the messages app is missing, "previews"}."""
	key = _LIVE.format(connection=conn.name)
	cached = frappe.cache.get_value(key)
	if cached is not None:
		return cached
	# every open Message Center asks at the same moment (realtime.messages_changed): one asks Channex, the rest wait for it
	try:
		turn = frappe.cache.lock(frappe.cache.make_key(key + ":turn"), timeout=30, blocking_timeout=_LIVE_WAIT)
		mine = turn.acquire()
	except RedisError:
		return _ask_live(conn, key)  # no cache, no turns: each one asks, as before
	try:
		cached = frappe.cache.get_value(key, use_local_cache=False)
		if cached is not None:
			return cached
		# Channex is slow today: the list does not wait any longer, it comes with no previews this time
		return _ask_live(conn, key) if mine else {"off": False, "previews": {}}
	finally:
		if mine:
			with suppress(RedisError):  # it ran out meanwhile, or the cache is gone
				turn.release()


def _ask_live(conn, key: str) -> dict:
	from kamra.channels import channex
	try:
		rows, _meta = channex.fetch_message_threads(conn, page=1)
	except channex.ChannexMessagingOff:
		live = {"off": True, "previews": {}}
		_pause(conn.name, "messaging_off", 3600)
	except channex.ChannexRateLimited:
		# shares the key with the rates push: no refresh calls Channex again for 20 s
		live = {"off": False, "previews": {}}
	except Exception:
		return {"off": False, "previews": {}}  # the index still lists; no previews this time
	else:
		# an Airbnb thread's text is cached only when the index holds it (a
		# hotel stay, or an inquiry on a hotel listing): a host's own listing
		# leaves nothing here
		airbnb = {str(r.get("id")) for r in rows
		          if str((r.get("attributes") or {}).get("provider") or "") == "AirBNB"}
		indexed = set(frappe.get_all(DT, filters={"connection": conn.name, "name": ("in", list(airbnb))},
		                             pluck="name")) if airbnb else set()
		live = {"off": False, "previews": {str(r.get("id")): _preview(r) for r in rows
		                                   if str(r.get("id")) not in airbnb or str(r.get("id")) in indexed}}
		if frappe.cache.get_value(_OFF.format(connection=conn.name)) == "messaging_off":
			# the app was installed meanwhile: the index catches up now
			frappe.cache.delete_value(_OFF.format(connection=conn.name))
			enqueue_messages_pull(conn.name)
	frappe.cache.set_value(key, live, expires_in_sec=20)
	return live


def _inquiry_stay(raw) -> dict:
	"""What the guest of an inquiry asks for, as the desk is shown it: dates,
	nights, room type (its id) and guests of the stored airbnb_inquiry. What
	was not read, or does not read as a date or a count, stays None."""
	kept = inquiry_of(raw) or {}

	def day(key: str) -> date | None:
		try:
			return date.fromisoformat(str(kept.get(key) or "")[:10])
		except ValueError:
			return None

	start, end = day("check_in"), day("check_out")
	nights = (end - start).days if start and end else 0
	return {
		"check_in": str(start) if start else None, "check_out": str(end) if end else None,
		"nights": nights if nights > 0 else None, "room_type": kept.get("room_type") or None,
		**{k: cint(kept[k]) if kept.get(k) is not None else None for k in ("adults", "children", "infants")},
	}


def _rows_out(rows: list, previews: dict) -> list[dict]:
	names = {r.reservation for r in rows if r.reservation}
	stays = {s.name: s for s in frappe.get_all("Reservation", filters={"name": ("in", list(names))},
		fields=["name", "guest_name", "check_in_date", "check_out_date", "nights", "room_type"])} \
		if names else {}
	# with no booking yet, what the guest picked on Airbnb (kept since HR-475)
	asks = {r.name: _inquiry_stay(r.airbnb_inquiry) for r in rows
	        if r.provider == "AirBNB" and not r.channex_booking_id and r.reservation not in stays}
	wanted = {s.room_type for s in [*stays.values(), *map(frappe._dict, asks.values())] if s.room_type}
	types = {t.name: t.room_type_name for t in frappe.get_all("Room Type", filters={
		"name": ("in", list(wanted))}, fields=["name", "room_type_name"])} if wanted else {}
	out = []
	for r in rows:
		stay = stays.get(r.reservation)
		inquiry = r.provider == "AirBNB" and not r.channex_booking_id  # HR-409: no booking yet
		ask = asks.get(r.name) or {}
		out.append({
			"thread": r.name, "provider": r.provider, "platform": platform(r.provider),
			"reservation": r.reservation if stay else None,
			"guest_name": (stay.guest_name if stay else None) or r.guest_name \
				or _unknown_guest(r.provider, inquiry),
			"inquiry": inquiry,
			"check_in": str(stay.check_in_date) if stay and stay.check_in_date else ask.get("check_in"),
			"check_out": str(stay.check_out_date) if stay and stay.check_out_date else ask.get("check_out"),
			"nights": cint(stay.nights) if stay else ask.get("nights"),
			"room_type": types.get(stay.room_type if stay else ask.get("room_type")),
			# only an inquiry's: a booking's guests are on the booking
			"adults": ask.get("adults"), "children": ask.get("children"), "infants": ask.get("infants"),
			"last_at": str(r.last_message_at) if r.last_message_at else None,
			"last_sender": r.last_sender or None,
			"unanswered": _unanswered(r),
			"no_reply_needed": bool(cint(r.no_reply_needed)),
			"is_closed": bool(cint(r.is_closed)),
			"preview": _("Image") if previews.get(r.name) == IMAGE_ONLY else previews.get(r.name, ""),
		})
	return out


def _channex_failure(exc: Exception, provider: str | None = None, sending: bool = False):
	from kamra.channels import channex
	if isinstance(exc, channex.ChannexRateLimited):
		frappe.throw(_("Channex is busy; try again in a minute."))
	detail = getattr(exc, "detail", "") or str(getattr(exc, "status", "")) or type(exc).__name__
	if sending:
		frappe.throw(_("{0} did not accept the message: {1}").format(platform(provider), detail[:200]))
	frappe.throw(_("Could not read the conversation from Channex: {0}").format(detail[:200]))


@frappe.whitelist()
@require_perm(DT, "reply_messages", scope=_SCOPE)
def threads(property: str, only_unanswered: int = 0):
	"""The property's OTA conversations: unanswered first, then the latest.
	{"app_missing": Channex's messages app is not installed, "threads"}."""
	admin = _is_admin()
	conn = _connection(property)
	if not conn:
		return {"app_missing": False, "connected": False, "is_admin": admin, "threads": []}
	live = _live(conn)
	if live["off"]:
		return {"app_missing": True, "connected": True, "is_admin": admin, "threads": []}
	out = _rows_out(_listed(property, _FIELDS), live["previews"])
	if cint(only_unanswered):
		out = [r for r in out if r["unanswered"]]
	out.sort(key=lambda r: not r["unanswered"])  # stable: the latest first within each group
	return {"app_missing": False, "connected": True, "is_admin": admin, "threads": out}


def read_thread(conn, thread: str, limit: int | None = None) -> list[dict]:
	"""A thread's messages, read live from Channex, oldest first: id,
	sender (guest, property or system), text, inserted_at (Channex's, UTC)
	attachments as Channex lists them, whether one of the hotel's is still on
	its way (pending) and whether the platform refused it afterwards (failed,
	and its code). No permission check here: the desk's `thread` and the
	assistant's context (kamra.assistant_conversations) each check their own.
	Channex's errors propagate."""
	from kamra.channels import channex
	items = channex.fetch_thread_messages(conn, thread, **({"limit": limit} if limit else {}))
	out = []
	for item in items:
		attrs = item.get("attributes") or {}
		code = str(attrs.get("error_code") or "")
		# a status Kamra does not know is not a failure
		failed = bool(code) or str(attrs.get("status") or "").lower() in ("failed", "error")
		out.append({
			"id": str(item.get("id") or ""),
			"sender": attrs.get("sender") if attrs.get("sender") in SENDERS else "system",
			"text": str(attrs.get("message") or ""), "inserted_at": attrs.get("inserted_at"),
			"attachments": list(attrs.get("attachments") or []),
			"pending": bool(attrs.get("pending_attachments")), "failed": failed, "error_code": code,
		})
	return out


@frappe.whitelist()
@require_perm(DT, "reply_messages", scope=_SCOPE)
def thread(property: str, thread: str):
	"""One conversation, read live from Channex, oldest message first."""
	from kamra.channels import channex
	row = _thread_row(property, thread)
	conn = _connection(property, required=True)
	head = _rows_out([row], {})[0]
	try:
		items = read_thread(conn, row.name)
	except channex.ChannexMessagingOff:
		return {"thread": head, "messages": [], "app_missing": True}
	except channex.ChannexError as exc:
		_channex_failure(exc)
	newest = max((str(m["inserted_at"]) for m in items if m["inserted_at"]), default=None)
	if newest:  # what this user's reply will answer (HR-453)
		frappe.cache.set_value(_SHOWN.format(thread=row.name, user=frappe.session.user), newest,
		                       expires_in_sec=SHOWN_TTL)
	_remember_files(row.name, items)
	messages = []
	for m in items:
		at = _local(m["inserted_at"])
		messages.append({
			"id": m["id"], "sender": m["sender"], "text": m["text"], "at": str(at) if at else None,
			"attachments": [{"index": i, "image": _maybe_image(a)} for i, a in enumerate(m["attachments"])],
			"pending": m["pending"] and not m["failed"],
			"failed": _refused_later(row.provider, m["error_code"]) if m["failed"] else None,
		})
	return {"thread": head, "messages": messages, "app_missing": False}


@frappe.whitelist(methods=["POST"])
@require_perm(DT, "reply_messages", scope=_SCOPE)
@retry_lost_race
def reply(property: str, thread: str, text: str):
	"""Answer the guest: the text goes to the thread in Channex, and from
	there to the guest on their platform."""
	from kamra.channels import channex
	text = (text or "").strip()
	if not text:
		frappe.throw(_("Nothing to send."))
	row = _thread_row(property, thread)
	conn = _connection(property, required=True)
	sent = outgoing(property, row.provider, row.reservation, text)
	try:
		created = channex.send_thread_message(conn, row.name, sent)
	except channex.ChannexError as exc:
		_channex_failure(exc, row.provider, sending=True)
	values = sent_values(row.name, created, shown_until(row.name))
	at = values["last_message_at"]
	frappe.db.set_value(DT, row.name, values)
	messages_changed(property)
	frappe.cache.delete_value(_LIVE.format(connection=conn.name))
	from kamra.assistant_conversations import staff_replied
	staff_replied(property, "ota", row.name, source="kamra", at=at, text=text)  # the assistant steps back 24 h
	return {"id": str(created.get("id") or ""), "sender": "property",
	        "text": str(created.get("message") or sent), "at": str(at), "attachments": []}


@frappe.whitelist(methods=["POST"])
@require_perm(DT, "reply_messages", scope=_SCOPE)
@chat_images.sends_once("ota", conversation="thread")
@retry_lost_race
def reply_image(property: str, thread: str, data: str, client_id: str):
	"""Answer the guest with an image (a data URL), by itself: the platforms take no text with it. {"sent": True,
	"id"}, or {"sent": False} with "busy" (the first request with this client_id is still at it) or "unsure" (it may
	have gone out). What was refused raises, as in `reply`."""
	from kamra.channels import channex
	row = _thread_row(property, thread)
	conn = _connection(property, required=True)
	image = chat_images.clean(chat_images.from_data_url(data))
	sent, answer = once(("channex image", conn.name, row.name, client_id), lambda: chat_images.deliver(
		lambda: channex.upload_attachment(conn, image),
		lambda file: channex.send_thread_attachment(conn, row.name, file), channex.ChannexError))
	frappe.cache.delete_value(_LIVE.format(connection=conn.name))
	if not sent:
		if answer is None:
			return {"sent": False, "unsure": True}
		_channex_failure(answer, row.provider, sending=True)
	values = sent_values(row.name, answer, shown_until(row.name))
	frappe.db.set_value(DT, row.name, values)
	messages_changed(property)
	from kamra.assistant_conversations import staff_replied
	staff_replied(property, "ota", row.name, source="kamra", at=values["last_message_at"], text="")
	return {"sent": True, "id": str(answer["id"])}


@frappe.whitelist(methods=["POST"])
@require_perm(DT, "reply_messages", scope=_SCOPE)
def no_reply_needed(property: str, thread: str):
	"""The guest's last message needs no answer (a "thanks"): the thread leaves
	the unanswered ones until the guest writes again (_sync_thread). Booking.com
	is told too, so it does not count it as unanswered; the other platforms have
	no such mark, so there it is Kamra's only (HR-436)."""
	from kamra.channels import channex
	row = _thread_row(property, thread)
	if row.provider == "BookingCom":
		conn = _connection(property, required=True)
		try:
			channex.mark_no_reply_needed(conn, row.name)
		except channex.ChannexError as exc:
			_channex_failure(exc, row.provider, sending=True)
	frappe.db.set_value(DT, row.name, "no_reply_needed", 1)
	messages_changed(property)
	from kamra.assistant_conversations import drop_no_reply_proposal
	drop_no_reply_proposal(property, row.name)
	return {"ok": True}


def _attachment_path(att) -> str:
	if isinstance(att, dict):
		att = att.get("url") or att.get("file") or att.get("path") or ""
	return str(att or "")


def _maybe_image(att) -> bool:
	"""False only for what its name says is something else (a PDF): the content is not known until it is asked for."""
	kind = mimetypes.guess_type(_attachment_path(att).split("?")[0])[0]
	return not kind or kind.startswith("image/")


def _refused_later(provider: str | None, code: str) -> str:
	"""What the desk reads on a message the platform refused after Channex had taken it."""
	if code:
		return _("{0} did not accept the message: {1}").format(platform(provider), code[:200])
	return _("{0} did not accept the message.").format(platform(provider))


def _remember_files(thread: str, items: list[dict]) -> dict[str, list[str]]:
	"""Where the files of these messages (read_thread) are, for `attachment`."""
	paths = {m["id"]: [_attachment_path(a) for a in m["attachments"]] for m in items if m["attachments"]}
	frappe.cache.set_value(_FILES.format(thread=thread), paths, expires_in_sec=FILES_TTL)
	return paths


@frappe.whitelist()
@require_perm(DT, "reply_messages", scope=_SCOPE)
def attachment(property: str, thread: str, message: str, index: int = 0):
	"""A file of the conversation, fetched from Channex and handed over (images
	shown, anything else downloaded). Its path is the one Channex gave when the
	conversation was read, never taken from the browser; the conversation is read
	again, once, for one that is not there or no longer opens."""
	from kamra.channels import channex
	row = _thread_row(property, thread)
	conn = _connection(property, required=True)
	idx = cint(index)

	def path(paths) -> str | None:
		files = (paths or {}).get(str(message or "")) or []
		return files[idx] if 0 <= idx < len(files) else None

	def fetch(where: str | None) -> tuple[bytes, str]:
		if not where:
			raise ValueError("no such attachment")
		return channex.fetch_attachment(conn, where)

	try:
		where = path(frappe.cache.get_value(_FILES.format(thread=row.name)))
		try:
			content, ctype = fetch(where)
		except (ValueError, channex.ChannexError) as exc:
			# the file is not there (any more); not that Channex is busy or away
			if isinstance(exc, channex.ChannexRateLimited) or not 400 <= getattr(exc, "status", 404) < 500:
				raise
			again = path(_remember_files(row.name, read_thread(conn, row.name)))
			if where and again == where:
				raise  # the same address: asking for it again gives the same
			content, ctype = fetch(again)
	except ValueError:
		frappe.throw(_("Attachment not found."), frappe.DoesNotExistError)
	except channex.ChannexError as exc:
		_channex_failure(exc)
	mime = chat_images.mime_of(content)
	extension = _INLINE.get(mime) or (".pdf" if (ctype or "").lower() == "application/pdf" else "")
	chat_images.serve(content, f"attachment-{idx + 1}{extension}", mime)


def _bookings_of(property: str, reservation: str) -> set[str]:
	"""The Channex booking ids whose applied revisions made `reservation`, on
	the property's Channex connections (a multi-room booking makes several
	reservations; one reservation normally has one booking)."""
	connections = frappe.get_all("Channel Manager Connection",
	                             filters={"property": property, "provider": "Channex"}, pluck="name")
	bookings = set()
	if connections:
		for rev in frappe.get_all("Channel Booking Revision", filters={
				"connection": ("in", connections), "status": ("in", ("Applied", "Acked")),
				"results": ("like", f"%{reservation}%")}, fields=["booking_id", "results"]):
			if rev.booking_id and reservation in _reservations_in(rev.results):
				bookings.add(rev.booking_id)
	return bookings


@frappe.whitelist()
@require_perm(DT, "reply_messages", scope=_SCOPE)
def for_reservation(property: str, reservation: str):
	"""The OTA conversations of one reservation, latest first: the threads
	linked to it, and those of any Channex booking whose revision made it (a
	multi-room booking has one thread and several reservations)."""
	if frappe.db.get_value("Reservation", reservation, "property") != property:
		return []
	bookings = _bookings_of(property, reservation)
	rows = frappe.get_all(DT, filters={"property": property, "reservation": reservation},
	                      fields=_FIELDS, order_by="last_message_at desc")
	if bookings:
		seen = {r.name for r in rows}
		rows += [r for r in frappe.get_all(DT, filters={"property": property,
			"channex_booking_id": ("in", list(bookings))}, fields=_FIELDS) if r.name not in seen]
	rows.sort(key=lambda r: str(r.last_message_at or ""), reverse=True)
	return [{"thread": r.name, "provider": r.provider, "platform": platform(r.provider),
	         "unanswered": _unanswered(r),
	         "last_at": str(r.last_message_at) if r.last_message_at else None} for r in rows]
