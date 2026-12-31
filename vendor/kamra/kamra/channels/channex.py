"""Channex.io adapter - https://docs.channex.io

API-first channel-manager infrastructure: self-serve signup, sandbox at
staging.channex.io, per-property pricing, certified with Booking.com,
Agoda, Expedia, Airbnb and more. The hotel brings its own Channex
account; api_key is a Channex user API key, external_property_id the
Channex property id, and mappings carry Channex room_type/rate_plan ids.

Bookings come in as booking revisions. The webhook (event: booking, at
/api/method/kamra.channel_manager.webhook?connection=<name>, with the same
secret on both sides or a signing key for its HMAC) is only a signal; the
worker reads the unacked revisions from the feed, applies each one, commits
and only then acks it - Channex wipes the guest's contact data from an
acked revision, and keeps an unacked one in the feed.
"""

from __future__ import annotations

import hashlib
import hmac
import time
from decimal import ROUND_HALF_UP, Decimal

import frappe
from frappe import _

DEFAULT_ENDPOINT = "https://app.channex.io/api/v1"
FEED_PAGE_LIMIT = 100


class ChannexError(Exception):
	"""A non-2xx answer from Channex. detail is short (<= 300 characters) and
	never the whole body."""

	def __init__(self, status: int, detail: str):
		self.status = status
		self.detail = str(detail or "")[:300]
		super().__init__(f"Channex {status}: {self.detail}")


class ChannexRateLimited(ChannexError):
	"""429: wait retry_after seconds (Retry-After; 60 when missing)."""

	def __init__(self, status: int, detail: str, retry_after: int = 60):
		super().__init__(status, detail)
		self.retry_after = retry_after


def _retry_after(value) -> int:
	try:
		seconds = int(str(value).strip())
	except (TypeError, ValueError):
		return 60
	return seconds if seconds > 0 else 60


def _send(conn, method: str, path: str, *, params: dict | None = None,
          payload=None) -> tuple[dict, dict]:
	"""One call to the Channex API: (the JSON of a 2xx, its headers with
	lower-case names). ChannexRateLimited on a 429, ChannexError on anything
	else; a timeout or a dropped connection is ChannexError(0, ...)."""
	import requests

	key = conn.get_password("api_key", raise_exception=False)
	base = (conn.endpoint or DEFAULT_ENDPOINT).rstrip("/")
	from kamra.lost_race import no_way_back
	no_way_back()
	try:
		res = requests.request(
			method, f"{base}/{path}", params=params, json=payload,
			headers={"user-api-key": key or ""}, timeout=20)
	except (requests.Timeout, requests.ConnectionError) as exc:
		# the host and path stay in the server log; the desk reads a sentence
		frappe.logger("kamra.channex").warning(f"{method} {path}: {type(exc).__name__}: {exc}")
		raise ChannexError(0, _("Could not reach Channex. Try again in a moment.")) from None
	headers = {str(k).lower(): v for k, v in (res.headers or {}).items()}
	if 200 <= res.status_code < 300:
		try:
			return res.json(), headers
		except ValueError:
			return {}, headers
	try:
		body = res.json()
		detail = str(body.get("errors") or body) if isinstance(body, dict) else str(body)
	except ValueError:
		detail = res.text or ""
	if res.status_code == 429:
		raise ChannexRateLimited(429, detail, _retry_after(headers.get("retry-after")))
	raise ChannexError(res.status_code, detail)


def _request(conn, method: str, path: str, *, params: dict | None = None,
             payload=None) -> dict:
	"""One call to the Channex API: the JSON of a 2xx, ChannexRateLimited on a
	429, ChannexError on anything else."""
	return _send(conn, method, path, params=params, payload=payload)[0]


def rate_limit_wait(headers: dict) -> int:
	"""Seconds to hold back according to the `RateLimit` header
	("<name>";r=<remaining>;t=<seconds>, ...): the longest t among the
	entries with nothing remaining, 0 when every one has some left. Names
	change, so it is read generically; a header that does not parse is 0."""
	wait = 0
	for entry in str((headers or {}).get("ratelimit") or "").split(","):
		fields = {}
		for part in entry.split(";")[1:]:
			key, _, value = part.strip().partition("=")
			fields[key] = value
		try:
			remaining, seconds = int(fields["r"]), int(fields["t"])
		except (KeyError, ValueError):
			continue
		if remaining <= 0:
			wait = max(wait, seconds)
	return wait


def _attributes(item: dict) -> dict:
	return dict(item.get("attributes") or {}, id=item.get("id"))


def fetch_feed(conn, page: int = 1, limit: int = FEED_PAGE_LIMIT) -> list[dict]:
	"""The unacked revisions of the connection's property, oldest first."""
	body = _request(conn, "GET", "booking_revisions/feed", params={
		"filter[property_id]": conn.external_property_id,
		"order[inserted_at]": "asc",
		"pagination[page]": page,
		"pagination[limit]": limit,
	})
	return [_attributes(item) for item in body.get("data") or []]


def fetch_revision(conn, revision_id: str) -> dict:
	return _attributes(_request(conn, "GET", f"booking_revisions/{revision_id}").get("data") or {})


def ack_revision(conn, revision_id: str) -> None:
	_request(conn, "POST", f"booking_revisions/{revision_id}/ack")


# ---------------------------------------------------------------------------
# Guest messages (Channex's unified messages API: Booking.com, Expedia and
# Airbnb only). It needs the "Channex Messages & Reviews" application on the
# property; without it every call answers 403.
# ---------------------------------------------------------------------------

MESSAGE_PAGE_LIMIT = 100
# provider -> the platform name staff know
MESSAGE_PROVIDERS = {"BookingCom": "Booking.com", "Expedia": "Expedia", "AirBNB": "Airbnb"}
ATTACHMENT_MAX_BYTES = 20 * 1024 * 1024


class ChannexMessagingOff(ChannexError):
	"""403 from the messages API: the property has not installed Channex's
	messages application."""


def _messages_request(conn, method: str, path: str, *, params: dict | None = None,
                      payload=None) -> dict:
	try:
		return _request(conn, method, path, params=params, payload=payload)
	except ChannexRateLimited:
		raise
	except ChannexError as exc:
		if exc.status == 403 and not isinstance(exc, ChannexMessagingOff):
			raise ChannexMessagingOff(exc.status, exc.detail) from None
		raise


def _thread_path(thread_id: str) -> str:
	"""message_threads/<id>: a Channex id is a UUID, nothing that walks the path."""
	tid = str(thread_id or "")
	if not tid or not all(c.isalnum() or c == "-" for c in tid):
		raise ValueError("Not a Channex message thread id.")
	return f"message_threads/{tid}"


def _related_id(item: dict, name: str) -> str:
	rel = ((item.get("relationships") or {}).get(name) or {}).get("data") or {}
	return str(rel.get("id") or "") if isinstance(rel, dict) else ""


def fetch_message_threads(conn, page: int = 1,
                          limit: int = MESSAGE_PAGE_LIMIT) -> tuple[list[dict], dict]:
	"""One page of the property's message threads (Channex's default order,
	newest created first): (rows as Channex sends them, meta). A row that
	names another property is dropped here too."""
	body = _messages_request(conn, "GET", "message_threads", params={
		"filter[property_id]": conn.external_property_id,
		"pagination[page]": page,
		"pagination[limit]": limit,
	})
	rows = []
	for item in body.get("data") or []:
		prop = _related_id(item, "property")
		if prop and prop != str(conn.external_property_id):
			continue
		rows.append(item)
	return rows, body.get("meta") or {}


def fetch_channel_listings(conn, channel_id: str) -> dict[str, str]:
	"""{listing_id: rate_plan_id} of the Airbnb listings this Channex channel
	maps to the connection's property (rate_plans[].settings.listing_id with
	a rate_plan_id). Empty when the channel is not AirBNB or not linked to
	conn.external_property_id."""
	cid = str(channel_id or "")
	if not cid or not all(c.isalnum() or c == "-" for c in cid):
		raise ValueError("Not a Channex channel id.")
	body = _request(conn, "GET", f"channels/{cid}")
	attrs = _attributes(body.get("data") or {})
	if attrs.get("channel") != "AirBNB" or \
			str(conn.external_property_id) not in [str(p) for p in attrs.get("properties") or []]:
		return {}
	return {str(rp["settings"]["listing_id"]): str(rp["rate_plan_id"]) for rp in attrs.get("rate_plans") or []
	        if isinstance(rp, dict) and rp.get("rate_plan_id")
	        and isinstance(rp.get("settings"), dict) and rp["settings"].get("listing_id")}


def fetch_live_feed_event(conn, event_id: str) -> dict:
	"""GET live_feed/{id}: the event's attributes.payload ({} if none), e.g.
	an Airbnb inquiry's message_thread_id and booking_details. ValueError on
	an id that is not [A-Za-z0-9-]+."""
	eid = str(event_id or "")
	if not eid or not all(c.isalnum() or c == "-" for c in eid):
		raise ValueError("Not a Channex live feed event id.")
	body = _request(conn, "GET", f"live_feed/{eid}")
	payload = _attributes(body.get("data") or {}).get("payload")
	return payload if isinstance(payload, dict) else {}


def fetch_thread_messages(conn, thread_id: str, limit: int = MESSAGE_PAGE_LIMIT) -> list[dict]:
	"""A thread's messages (id, attributes, relationships), oldest first."""
	body = _messages_request(conn, "GET", f"{_thread_path(thread_id)}/messages",
	                         params={"pagination[limit]": limit})
	rows = [item for item in body.get("data") or [] if isinstance(item, dict)]
	return sorted(rows, key=lambda item: str((item.get("attributes") or {}).get("inserted_at") or ""))


def _post_message(conn, path: str, text: str) -> dict:
	"""The guest gets it once: a request made again after a lost race gets the answer of the first go (lost_race.once). By
	its text and not its path: the booking with no thread on the first go may have one by the second."""
	from kamra.lost_race import once

	def post() -> tuple[bool, dict | ChannexError]:
		try:
			return True, _messages_request(conn, "POST", path, payload={"message": {"message": text}})
		except ChannexError as exc:
			return False, exc

	sent, answer = once(("channex", conn.name, text), post)
	if not sent:
		raise answer
	return answer


def send_thread_message(conn, thread_id: str, text: str) -> dict:
	"""Post a text into the thread: the created message's attributes (with id)."""
	body = _post_message(conn, f"{_thread_path(thread_id)}/messages", text)
	return _attributes(body.get("data") or {})


def send_booking_message(conn, booking_id: str, text: str) -> dict:
	"""POST bookings/<id>/messages: the hotel's first message on a booking with no thread yet (Channex opens it).
	The created message's attributes, with its id and the thread_id Channex filed it under. 403: the messages
	application is missing (ChannexMessagingOff); 422: the OTA takes no message on this booking."""
	bid = str(booking_id or "")
	if not bid or not all(c.isalnum() or c == "-" for c in bid):
		raise ValueError("Not a Channex booking id.")
	body = _post_message(conn, f"bookings/{bid}/messages", text)
	data = body.get("data") or {}
	return {**_attributes(data), "thread_id": _related_id(data, "message_thread")}


def upload_attachment(conn, content: bytes) -> str:
	"""Leave an image (a JPEG) with Channex: the id a message takes it by. The guest gets nothing yet."""
	import base64

	body = _messages_request(conn, "POST", "attachments", payload={"attachment": {
		"file": base64.b64encode(content).decode(), "file_name": f"hotel-{frappe.generate_hash(length=8)}.jpg",
		"file_type": "image/jpeg"}})
	return _created(body)["id"]


def send_thread_attachment(conn, thread_id: str, attachment_id: str) -> dict:
	"""Post an uploaded image into the thread: the created message's attributes (with id). It goes with no text:
	Channex drops the image of a message that has one. For lost_race.once, which the caller asks."""
	body = _messages_request(conn, "POST", f"{_thread_path(thread_id)}/messages",
	                         payload={"message": {"attachment_id": attachment_id}})
	try:
		return _created(body)
	except ChannexError as exc:  # it took the request: the image may have gone out
		raise ChannexError(0, exc.detail) from None


def _created(body) -> dict:
	"""What Channex says it made; an answer without it is a refusal."""
	data = body.get("data") if isinstance(body, dict) else None
	if not isinstance(data, dict) or not data.get("id"):
		raise ChannexError(422, _("Channex did not say it took the image."))
	return _attributes(data)


def mark_no_reply_needed(conn, thread_id: str) -> None:
	"""Booking.com only: the guest's last message needs no answer."""
	_messages_request(conn, "POST", f"{_thread_path(thread_id)}/no_reply_needed")


def _relative_attachment(rel: str) -> str:
	"""The attachment's path under the API endpoint; ValueError for anything
	that is not a plain relative path (a scheme, a host, '..', '//')."""
	from urllib.parse import urlsplit

	text = str(rel or "").strip()
	parts = urlsplit(text)
	if (not text or parts.scheme or parts.netloc or text.startswith("//") or "\\" in text
	        or ".." in text.split("?")[0].split("/") or any(ord(c) < 32 for c in text)):
		raise ValueError("Not a relative Channex attachment path.")
	return text.lstrip("/")


def fetch_attachment(conn, rel: str) -> tuple[bytes, str]:
	"""An attachment a guest sent, read with the connection's key from
	<endpoint>/<rel>: (content, content-type). rel must be relative."""
	from urllib.parse import urljoin, urlsplit

	import requests

	path = _relative_attachment(rel)
	key = conn.get_password("api_key", raise_exception=False)
	base = (conn.endpoint or DEFAULT_ENDPOINT).rstrip("/")
	url, api_host = f"{base}/{path}", urlsplit(base).netloc
	for _hop in range(4):
		# the key goes to Channex's own host only: a redirect to storage
		# (another host) is followed without it
		headers = {"user-api-key": key or ""} if urlsplit(url).netloc == api_host else {}
		try:
			res = requests.get(url, headers=headers, timeout=20, stream=True, allow_redirects=False)
		except (requests.Timeout, requests.ConnectionError) as exc:
			raise ChannexError(0, type(exc).__name__) from None
		if res.status_code not in (301, 302, 303, 307, 308) or not res.headers.get("location"):
			break
		url = urljoin(url, res.headers["location"])
		res.close()
		if urlsplit(url).scheme != "https" and urlsplit(base).scheme == "https":
			raise ChannexError(0, "attachment redirect is not https")
	try:
		if res.status_code == 429:
			raise ChannexRateLimited(429, "rate limited", _retry_after(res.headers.get("retry-after")))
		if res.status_code == 403:
			raise ChannexMessagingOff(403, "forbidden")
		if not 200 <= res.status_code < 300:
			raise ChannexError(res.status_code, "attachment not available")
		content = b""
		for chunk in res.iter_content(64 * 1024):
			content += chunk
			if len(content) > ATTACHMENT_MAX_BYTES:
				raise ChannexError(413, "attachment too large")
		ctype = str(res.headers.get("content-type") or "application/octet-stream").split(";")[0].strip()
		return content, ctype
	finally:
		res.close()


def verify_signature(secret: str, timestamp: str, signatures: str, raw_body: bytes,
                     now: float | None = None, tolerance: int = 300) -> bool:
	"""Channex's webhook HMAC: hex(HMAC_SHA256(secret, f"{timestamp}.{raw_body}"))
	in x-hmac-signature-256 (two, comma-separated, while a key rotates), with
	x-hmac-timestamp no more than `tolerance` seconds away."""
	if not (secret and timestamp and signatures):
		return False
	try:
		sent_at = int(str(timestamp).strip())
	except ValueError:
		return False
	if abs((time.time() if now is None else now) - sent_at) > tolerance:
		return False
	expected = hmac.new(str(secret).encode(), f"{sent_at}.".encode() + (raw_body or b""),
	                    hashlib.sha256).hexdigest()
	return any(hmac.compare_digest(expected, s.strip().lower())
	           for s in str(signatures).split(","))


_ARI_ID_FIELD = {"availability": "room_type_id", "restrictions": "rate_plan_id"}


def _ari_value(field: str, value):
	if field == "rate":
		# a decimal string: Channex refuses a bare float with decimals
		return str(Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
	if field == "rates":
		# a plan priced per person: one rate per occupancy, by occupancy
		return [{"occupancy": int(r["occupancy"]), "rate": _ari_value("rate", r["rate"])}
		        for r in sorted(value, key=lambda r: int(r["occupancy"]))]
	if field == "availability":
		return int(value)
	return value


def _change_key(id_field: str, obj: dict) -> tuple:
	return (str(obj.get(id_field)), obj.get("date"), obj.get("date_from"), obj.get("date_to"))


def push_ari_changes(conn, kind: str, changes: list[dict]) -> dict:
	"""Send ARI changes, in the order given, in ONE call: kind is
	"availability" or "restrictions", changes the output of
	channel_ari.compress ({external_id, date | date_from + date_to, values}).
	Returns {"task_ids", "rejected": [change + "reasons": {field: [why]}],
	"wait": seconds the RateLimit header asks to hold back}. A rejected value
	does not fail the call: Channex applies the others and lists it under
	meta.warnings. ChannexRateLimited on a 429, ChannexError otherwise."""
	id_field = _ARI_ID_FIELD[kind]
	values, by_key = [], {}
	for change in changes:
		obj = {"property_id": conn.external_property_id, id_field: change["external_id"]}
		if change.get("date"):
			obj["date"] = change["date"]
		else:
			obj["date_from"], obj["date_to"] = change["date_from"], change["date_to"]
		for field, value in (change.get("values") or {}).items():
			obj[field] = _ari_value(field, value)
		values.append(obj)
		by_key.setdefault(_change_key(id_field, obj), change)
	body, headers = _send(conn, "POST", kind, payload={"values": values})
	rejected = []
	for warning in (body.get("meta") or {}).get("warnings") or []:
		change = by_key.get(_change_key(id_field, warning)) or {
			"external_id": warning.get(id_field), "date": warning.get("date"),
			"date_from": warning.get("date_from"), "date_to": warning.get("date_to"), "values": {}}
		rejected.append(dict(change, reasons=warning.get("warning") or {}))
	return {"task_ids": [d.get("id") for d in body.get("data") or [] if d.get("id")],
	        "rejected": rejected, "wait": rate_limit_wait(headers)}


def _all_pages(conn, path: str, params: dict) -> list[dict]:
	items, page = [], 1
	while True:
		body = _request(conn, "GET", path, params=dict(
			params, **{"pagination[page]": page, "pagination[limit]": 100}))
		data = body.get("data") or []
		items += data
		total = (body.get("meta") or {}).get("total")
		if len(data) < 100 or (total is not None and len(items) >= int(total)):
			return items
		page += 1


def fetch_property_details(conn) -> dict:
	"""The property, its room types and their rate plans, for the mapping
	import: {hotel_id, hotel_name, currency, timezone, per_rate_plan: True,
	rooms: [{room_id, room_name, count_of_rooms, rateplans: [{rateplan_id,
	rateplan_name, sell_mode, currency}]}]}. Channex prices each rate plan, so
	the import maps one Kamra plan to each."""
	pid = conn.external_property_id
	prop = _attributes(_request(conn, "GET", f"properties/{pid}").get("data") or {})
	scope = {"filter[property_id]": pid}
	rooms, by_id = [], {}
	for item in _all_pages(conn, "room_types", scope):
		attrs = item.get("attributes") or {}
		room = {"room_id": str(item.get("id")), "room_name": attrs.get("title"),
		        "count_of_rooms": attrs.get("count_of_rooms"), "rateplans": []}
		rooms.append(room)
		by_id[room["room_id"]] = room
	for item in _all_pages(conn, "rate_plans", scope):
		attrs = item.get("attributes") or {}
		room_id = (((item.get("relationships") or {}).get("room_type") or {}).get("data") or {}).get("id")
		room = by_id.get(str(room_id))
		if room is None:
			continue
		room["rateplans"].append({"rateplan_id": str(item.get("id")), "rateplan_name": attrs.get("title"),
		                          "sell_mode": attrs.get("sell_mode"), "currency": attrs.get("currency")})
	return {"hotel_id": prop.get("id") or pid, "hotel_name": prop.get("title"),
	        "currency": prop.get("currency"), "timezone": prop.get("timezone"),
	        "per_rate_plan": True, "rooms": rooms}


def fetch_rate_occupancies(conn) -> dict[str, list[int]]:
	"""{rate_plan_id: [occupancy, ...]} (ascending) for the property's rate
	plans priced per person, with the occupancies Kamra prices on each: a
	plan with manual rates, every option (or 1..occ_adults of its room type
	when Channex lists none); an auto plan, its primary option - Channex
	works out the others from it. A per_room plan, or a derived or cascade
	one (priced from another plan), is not listed: it takes one rate."""
	scope = {"filter[property_id]": conn.external_property_id}
	out: dict[str, list[int]] = {}
	bare: dict[str, str] = {}  # manual plans without options: their room type
	for item in _all_pages(conn, "rate_plans", scope):
		attrs = item.get("attributes") or {}
		mode = attrs.get("rate_mode") or "manual"
		if attrs.get("sell_mode") != "per_person" or mode not in ("manual", "auto"):
			continue
		options = [o for o in attrs.get("options") or [] if o.get("occupancy")]
		if mode == "auto":
			options = [o for o in options if o.get("is_primary")]
		occupancies = sorted({int(o["occupancy"]) for o in options})
		if occupancies:
			out[str(item.get("id"))] = occupancies
		elif mode == "manual":
			bare[str(item.get("id"))] = str(
				(((item.get("relationships") or {}).get("room_type") or {}).get("data") or {}).get("id"))
	if bare:
		adults = {str(r.get("id")): int((r.get("attributes") or {}).get("occ_adults") or 0)
		          for r in _all_pages(conn, "room_types", scope)}
		for rate_id, room_id in bare.items():
			if adults.get(room_id):
				out[rate_id] = list(range(1, adults[room_id] + 1))
	return out


def push_ari(conn, snapshot) -> tuple[bool, str]:
	"""The seam's whole-snapshot push, as ranges, in two calls at most (one
	availability, one restrictions). Channex connections normally go through
	the outbox (kamra.channel_ari), which sends only what changed."""
	from kamra.channel_ari import compress
	availability, rates = {}, {}
	for rt in snapshot:
		room = availability.setdefault(rt["external_room_id"], {})
		for d in rt["days"]:
			room[d["date"]] = {"availability": d["available"]}
			if rt.get("external_rate_id") and float(d.get("rate") or 0) > 0:
				rates.setdefault(rt["external_rate_id"], {})[d["date"]] = {"rate": d["rate"]}
	sent = {}
	try:
		for kind, cells in (("availability", availability), ("restrictions", rates)):
			changes = compress(cells)
			if changes:
				push_ari_changes(conn, kind, changes)
				sent[kind] = sum(len(c) for c in cells.values())
	except ChannexError as exc:
		return False, exc.detail[:280] or str(exc)[:280]
	return True, f"{sent.get('availability', 0)} availability, {sent.get('restrictions', 0)} rate values"


def _amount(value) -> float:
	return float(value or 0)


def _notes(rev: dict) -> str:
	"""What reception needs from the revision: the guest's notes, the arrival
	time and the extra services. Never the card guarantee."""
	lines = [rev.get("notes") or ""]
	if rev.get("arrival_hour"):
		lines.append(_("Arrival time: {0}").format(rev["arrival_hour"]))
	for s in rev.get("services") or []:
		lines.append(_("Service: {0} × {1}, {2} {3}").format(
			s.get("name") or s.get("type") or "", s.get("persons") or "",
			s.get("total_price") or "", rev.get("currency") or ""))
	return "\n".join(line for line in lines if line)


def _penalty_from(rooms: list) -> str | None:
	"""When the channel starts charging a cancellation (HR-380): the earliest
	`from` of a rooms[].meta.cancel_penalties entry with an amount, over all
	the rooms - an ISO instant in UTC, as Channex sends it - or None."""
	starts = []
	for room in rooms or []:
		for p in (room.get("meta") or {}).get("cancel_penalties") or []:
			try:
				charged = _amount(p.get("amount")) > 0
			except (TypeError, ValueError):
				continue
			if charged and p.get("from"):
				starts.append(str(p["from"]))
	return min(starts) if starts else None


def _penalties_of(room: dict) -> list[dict] | None:
	"""HR-423: this room's rooms[].meta.cancel_penalties as the channel sends
	them - [{from, amount, currency}], `from` an ISO instant in UTC - for the
	hotel's copy of the booking (kamra.channel_payments.PENALTIES_FIELD); None
	when the channel sends none."""
	out = []
	for p in (room.get("meta") or {}).get("cancel_penalties") or []:
		try:
			amount = _amount(p.get("amount"))
		except (TypeError, ValueError):
			continue
		if p.get("from"):
			out.append({"from": str(p["from"]), "amount": amount, "currency": str(p.get("currency") or "")})
	return out or None


def _cancellation_fee(rev: dict) -> tuple[float | None, bool]:
	"""What the platform charges for this cancellation, 0 when the hotel waived
	it there: its "Cancellation Fee" service, on the booking or, without one,
	on its rooms (docs.channex.io, Bookings Collection, Booking.com's "Booking
	Cancellation"). (None, False) when it does not say; (None, True) when what
	it sends cannot be read for sure: a fee that is not an amount, or no fee on
	a booking that now costs 0."""
	def fees(services):
		return [s for s in services or [] if isinstance(s, dict) and "cancellation fee" in (
			str(s.get("type") or "").strip().lower(), str(s.get("name") or "").strip().lower())]

	said = fees(rev.get("services")) or [
		s for room in rev.get("rooms") or [] for s in fees(room.get("services"))]
	try:
		if not said:
			return None, rev.get("amount") not in (None, "") and float(rev["amount"]) == 0
		amounts = [float(s.get("total_price")) for s in said]
	except (TypeError, ValueError):
		return None, True
	if not all(0 <= a < float("inf") for a in amounts):
		return None, True
	return round(sum(amounts), 2), False


def _full_name(person: dict) -> str:
	return " ".join(p for p in (person.get("name"), person.get("surname")) if p).strip()


def _stays_in(room: dict, booker: str) -> str:
	"""Who stays in this room: its first named guest (rooms[].guests), or the
	one who booked - also when the room has the same name, only shorter."""
	from kamra.channel_manager import _same_person
	for g in room.get("guests") or []:
		name = _full_name(g) if isinstance(g, dict) else ""
		if name:
			return booker if booker and _same_person(name, booker) else name
	return booker


def revision_events(revision: dict) -> list[dict]:
	"""A Channex booking revision -> Kamra's normalized events.

	One event per room; ota_ref is the OTA's reservation code for a single
	room and "<code>-<n>" for each room of a multi-room booking (the AioSell
	convention), so each room is its own idempotent reservation and a cancel
	reaches them all through booking_id."""
	rev = revision or {}
	booking_id = str(rev.get("ota_reservation_code") or rev.get("unique_id")
	                 or rev.get("booking_id") or "")
	channel = rev.get("ota_name") or "OTA"
	revision_id = rev.get("id") or ""
	status = (rev.get("status") or "new").lower()
	if status == "cancelled":
		fee, unclear = _cancellation_fee(rev)
		return [{"event": "cancel", "booking_id": booking_id, "ota_ref": booking_id,
		         "channel": channel, "revision_id": revision_id, "currency": rev.get("currency") or "",
		         "cancellation_fee": fee, "fee_unclear": unclear}]

	event = "modify" if status == "modified" else "book"
	customer = rev.get("customer") or {}
	booker = _full_name(customer)
	rooms = rev.get("rooms") or []
	multi = len(rooms) > 1
	commission = _amount(rev.get("ota_commission"))
	rooms_total = sum(_amount(r.get("amount")) for r in rooms)
	notes = _notes(rev)
	# who collects the room money and when the channel starts charging a
	# cancellation (HR-380, kamra.channel_payments); never the card itself
	penalty_from = _penalty_from(rooms)

	out = []
	for i, room in enumerate(rooms):
		occ = room.get("occupancy") or {}
		days = room.get("days") or {}
		if multi:
			total = _amount(room.get("amount")) or sum(_amount(v) for v in days.values())
			share = round(commission * total / rooms_total, 2) if rooms_total else 0.0
		else:
			total = _amount(rev.get("amount")) or _amount(room.get("amount"))
			share = commission
		guest_name = _stays_in(room, booker)
		out.append({
			"event": event,
			"booking_id": booking_id,
			"ota_ref": f"{booking_id}-{i}" if multi else booking_id,
			"revision_id": revision_id,
			"channel": channel,
			"room_type_external_id": room.get("room_type_id") or "",
			# An Occupancy option (or a derived plan) books under its own id; the
			# real plan, the one Kamra maps, comes in meta.parent_rate_plan_id.
			"external_rate_id": (room.get("meta") or {}).get("parent_rate_plan_id")
			or room.get("rate_plan_id"),
			"check_in": room.get("checkin_date") or rev.get("arrival_date"),
			"check_out": room.get("checkout_date") or rev.get("departure_date"),
			"adults": int(occ.get("adults") or 2),
			"children": int(occ.get("children") or 0),
			"guest_name": guest_name or "OTA Guest",
			"booked_by": booker if booker != guest_name else "",
			"phone": customer.get("phone") or "",
			"email": customer.get("mail") or "",
			"total": total,
			"nightly": [{"date": d, "amount": _amount(v)} for d, v in sorted(days.items())],
			"currency": rev.get("currency") or "",
			"commission": share,
			"notes": notes,
			"payment_collect": rev.get("payment_collect"),
			"payment_type": rev.get("payment_type"),
			"penalty_from": penalty_from,
			"cancel_penalties": _penalties_of(room),
		})
	return out


def parse_webhook(conn, payload) -> list[dict]:
	"""Kept for callers of the provider seam. Channex's booking webhook is a
	signal ({event, payload: {booking_id, property_id, revision_id}}) and
	parses to nothing - the booking comes from the feed. A payload that does
	carry the revision (send_data) parses as that revision."""
	body = (payload or {}).get("payload") or {}
	if not body.get("rooms"):
		return []
	return revision_events(body)
