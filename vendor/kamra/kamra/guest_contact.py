"""Start a conversation with a guest from the desk: from their profile or
from their booking (HR-430).

Until now the desk could only answer: the OTA inbox and the WhatsApp inbox
reply to a guest who wrote first. Here the desk writes first, by one of
three channels, and the reply lands where replies always land:

- the guest's platform (Booking.com, Expedia, Airbnb through Channex): an
  existing thread of that booking gets the message (channel_messages.reply);
  a booking without one gets Channex's bookings/<id>/messages, which opens
  the thread, and the thread enters the index at once;
- WhatsApp: free text inside the guest's 24-hour window; past it, the
  connection's conversation-start template (tpl_contact: {{1}} guest name,
  {{2}} stay dates, {{3}} the message), only about a booking (a template
  without one would be marketing);
- email: a plain email from Kamra (an app may replace it with its own,
  override_whitelisted_methods); Kamra does not receive the answer.

Who, where and in what language always come from the server: the number,
the address and the Channex booking are read from the guest and the
booking, never taken from the browser. A booking or a guest of another
property is refused before any call goes out. A send from here is a staff
reply: the messaging assistant steps back 24 hours (staff_replied).

The booking's language: the last non-empty answer of the
`kamra_reservation_language` hook (an app that knows the language a guest
booked in), else the property's booking language, else es.
"""

from __future__ import annotations

import re
from html import escape

import frappe
from frappe import _
from frappe.utils import getdate, now_datetime, nowdate

from kamra.authz import assert_property_access, require_perm
from kamra.lost_race import can_go_again, retry_lost_race
from kamra.panel_language import kept_lang

OTA_DT = "Channel Message Thread"
WA_DT = "WhatsApp Message"
PERM = "reply_messages"
LANG_HOOK = "kamra_reservation_language"  # apps return "es"/"pt"/"en"… for a Reservation doc, or None
META_LANG = {"pt": "pt_BR"}  # Kamra code -> Meta template language code; the rest as they are
TEMPLATE_LANGS = ("es", "pt", "en")  # the languages tpl_contact is approved in; anything else -> "en"
MAX_TEXT = 900  # = whatsapp.FOLLOWUP_MAX
# the site a booking came from (channel_manager.canonical_channel) -> Channex's messages provider
OTA_PROVIDERS = {"Booking.com": "BookingCom", "Expedia": "Expedia", "Airbnb": "AirBNB"}
# a stay that is no longer (or never was) one the guest is coming to
_GONE = ("Cancelled", "No Show")
# the body of tpl_contact as approved, per language; {{3}} is the desk's message, filled in by the dialog
TEMPLATE_PREVIEW = {
	"es": "Hola {{1}}, te escribimos desde el Hotel Roosevelt por tu reserva del {{2}}:\n\n{{3}}\n\n"
	      "Puedes responder a este mensaje.",
	"pt": "Olá {{1}}, escrevemos do Hotel Roosevelt sobre a sua reserva de {{2}}:\n\n{{3}}\n\n"
	      "Pode responder a esta mensagem.",
	"en": "Hi {{1}}, this is Hotel Roosevelt writing about your booking for {{2}}:\n\n{{3}}\n\n"
	      "You can reply to this message.",
}
MONTHS = {
	"es": ("enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto", "septiembre",
	       "octubre", "noviembre", "diciembre"),
	"pt": ("janeiro", "fevereiro", "março", "abril", "maio", "junho", "julho", "agosto", "setembro",
	       "outubro", "novembro", "dezembro"),
	"en": ("January", "February", "March", "April", "May", "June", "July", "August", "September",
	       "October", "November", "December"),
}


# ---------------------------------------------------------------------------
# Who, which booking, what language
# ---------------------------------------------------------------------------


def _may(doctype: str) -> bool:
	return bool(frappe.has_permission(doctype, PERM, ignore_share_permissions=True))


def _reference_reservation(property: str, guest: str) -> str | None:
	"""D-S430-4: the guest's stay in this property that is in progress, else
	the next one by arrival, else the latest; None when they have none here
	but cancelled ones (a cancelled stay is no booking to write about)."""
	base = {"property": property, "guest": guest}
	for filters, order in (
			({"status": "Checked In"}, "check_in_date desc"),
			({"status": ("not in", (*_GONE, "Checked In", "Checked Out")), "check_in_date": (">=", nowdate())},
			 "check_in_date asc"),
			({"status": ("not in", _GONE)}, "check_in_date desc")):
		name = frappe.db.get_value("Reservation", {**base, **filters}, "name", order_by=order)
		if name:
			return name
	return None


def _language(res, fallback: str | None) -> str:
	lang = None
	if res is not None:
		for path in reversed(frappe.get_hooks(LANG_HOOK) or []):
			value = frappe.get_attr(path)(res)
			if value:
				lang = value
				break
	return (str(lang or fallback or "es").strip().lower()[:2]) or "es"


def _context(property: str, reservation: str | None = None, guest: str | None = None) -> frappe._dict:
	"""The booking (a Reservation doc, or None), the guest (name, first_name,
	full_name, phone, email; or None), the property and the language. A
	booking or a guest that is not this property's: PermissionError, before
	anything is sent. A guest belongs to a property where they have a stay."""
	assert_property_access(property)
	if not reservation and not guest:
		frappe.throw(_("Name the booking or the guest."))
	res = None
	if reservation:
		if frappe.db.get_value("Reservation", reservation, "property") != property:
			frappe.throw(_("This booking is not this property's."), frappe.PermissionError)
		res = frappe.get_doc("Reservation", reservation)
		if guest and res.guest != guest:
			frappe.throw(_("This guest is not this booking's."), frappe.PermissionError)
		guest = res.guest
	elif not frappe.db.exists("Reservation", {"guest": guest, "property": property}):
		frappe.throw(_("This guest has no stay at this property."), frappe.PermissionError)
	else:
		ref = _reference_reservation(property, guest)
		res = frappe.get_doc("Reservation", ref) if ref else None
	person = frappe.db.get_value("Guest", guest, ["name", "first_name", "full_name", "phone", "email"],
	                             as_dict=True) if guest else None
	if person and res:
		from kamra.guest_email import of_booking
		person.email = of_booking(res)
	prop = frappe.db.get_value("Property", property, ["property_name", "booking_language"], as_dict=True) or \
		frappe._dict()
	return frappe._dict(property=property, prop=prop, reservation=res, guest=person,
	                    language=_language(res, prop.booking_language))


def stay_dates(check_in, check_out, lang: str) -> str:
	"""{{2}} of the template: «12 al 15 de enero», «12 a 15 de janeiro»,
	«January 12 to 15»; across months, «30 de enero al 2 de febrero» and so
	on. A language without its own words: en."""
	start, end = getdate(check_in), getdate(check_out)
	lang = lang if lang in MONTHS else "en"
	m1, m2 = MONTHS[lang][start.month - 1], MONTHS[lang][end.month - 1]
	same = (start.year, start.month) == (end.year, end.month)
	if lang == "es":
		return f"{start.day} al {end.day} de {m2}" if same else f"{start.day} de {m1} al {end.day} de {m2}"
	if lang == "pt":
		return f"{start.day} a {end.day} de {m2}" if same else f"{start.day} de {m1} a {end.day} de {m2}"
	return f"{m1} {start.day} to {end.day}" if same else f"{m1} {start.day} to {m2} {end.day}"


def _template_lang(lang: str) -> str:
	return lang if lang in TEMPLATE_LANGS else "en"


def _first_name(ctx) -> str:
	g = ctx.guest
	return ((g.first_name or g.full_name) if g else None) or \
		((ctx.reservation.guest_name or "").split(" ")[0] if ctx.reservation else "") or ""


# ---------------------------------------------------------------------------
# The three channels
# ---------------------------------------------------------------------------


def _ota(ctx) -> dict:
	"""The platform channel, with what start_ota needs (_booking, _conn)."""
	from kamra import channel_messages as cmsg
	from kamra.channel_manager import canonical_channel
	out = {"channel": "ota", "provider": None, "platform": None, "available": False, "reason": None,
	       "thread": None, "_booking": None, "_conn": None}
	res = ctx.reservation
	bookings = cmsg._bookings_of(ctx.property, res.name) if res else set()
	if len(bookings) > 1:
		out["reason"] = _("This stay is linked to more than one platform booking")
		return out
	ota_name = ""
	if bookings:
		out["_booking"] = next(iter(bookings))
		connections = frappe.get_all("Channel Manager Connection",
		                             filters={"property": ctx.property, "provider": "Channex"}, pluck="name")
		ota_name = frappe.db.get_value("Channel Booking Revision", {
			"connection": ("in", connections), "booking_id": out["_booking"],
			"status": ("in", ("Applied", "Acked"))}, "ota_name", order_by="creation desc") or ""
	provider = OTA_PROVIDERS.get(canonical_channel(ota_name) or "")
	if not provider:
		out["reason"] = _("Despegar has no guest messages") if "despegar" in ota_name.lower() else \
			_("This booking did not come from Booking.com, Expedia or Airbnb")
		return out
	out.update(provider=provider, platform=cmsg.platform(provider))
	conn = cmsg._connection(ctx.property)
	if not conn or cmsg._live(conn)["off"]:
		out["reason"] = _("Channex's messages app is not installed")
		return out
	out.update(available=True, _conn=conn, thread=next(
		(t["thread"] for t in cmsg.for_reservation(ctx.property, res.name) if t["provider"] == provider), None))
	return out


def _number(property: str, phone: str | None) -> str | None:
	"""The guest's WhatsApp number as the inbox keeps it: the form a
	conversation with them already uses, else digits only (Meta's form)."""
	from kamra.assistant_conversations import _forms
	from kamra.whatsapp import is_bsuid
	raw = str(phone or "").strip()
	if not raw:
		return None
	if is_bsuid(raw):
		return raw
	forms = _forms(re.sub(r"\D", "", raw))
	if not forms:
		return None
	known = frappe.get_all(WA_DT, filters={"property": property},
	                       or_filters=[["from_number", "in", forms], ["to_number", "in", forms]],
	                       fields=["direction", "from_number", "to_number"], order_by="creation desc", limit=1)
	if known:
		row = known[0]
		return row.from_number if row.direction == "Inbound" else row.to_number
	return forms[0]


def _whatsapp(ctx) -> dict:
	"""The WhatsApp channel, with what start_whatsapp needs (_template, _args, _lang)."""
	from kamra import whatsapp
	out = {"channel": "whatsapp", "available": False, "reason": None, "number": None, "session_open": False,
	       "via": None, "template_preview": None, "_template": None, "_args": None, "_lang": None}
	if not whatsapp.has_connection(ctx.property):
		out["reason"] = _("WhatsApp is not connected")
		return out
	number = _number(ctx.property, ctx.guest.phone if ctx.guest else None)
	if not number:
		out["reason"] = _("No phone number")
		return out
	out["number"] = number
	if whatsapp._window_open(ctx.property, number):
		out.update(available=True, session_open=True, via="text")
		return out
	res = ctx.reservation
	if not res:
		out["reason"] = _("No booking: only within 24 hours of the guest's last message")
		return out
	template = (whatsapp._conn(ctx.property) or frappe._dict()).get("tpl_contact")
	if not template:
		out["reason"] = _("No approved template to write after 24 hours")
		return out
	lang = _template_lang(ctx.language)
	name, dates = _first_name(ctx) or "-", stay_dates(res.check_in_date, res.check_out_date, lang)
	out.update(available=True, via="template", _template=template, _args=[name, dates],
	           _lang=META_LANG.get(lang, lang),
	           template_preview=TEMPLATE_PREVIEW[lang].replace("{{1}}", name).replace("{{2}}", dates))
	return out


def _email(ctx) -> dict:
	email = (ctx.guest.email or "").strip() if ctx.guest else ""
	return {"channel": "email", "available": bool(email), "reason": None if email else _("No email address"),
	        "to": email or None}


def _public(channel: dict) -> dict:
	return {k: v for k, v in channel.items() if not k.startswith("_")}


@frappe.whitelist()
def options(property: str, reservation: str | None = None, guest: str | None = None) -> dict:
	"""What the «Start a conversation» dialog offers for a booking or a guest:
	each channel the user may use (platform and email: Channel Message
	Thread · reply_messages; WhatsApp: WhatsApp Message · reply_messages),
	whether it can be used now and why not, and the one proposed (platform,
	else WhatsApp, else email)."""
	may_ota, may_wa = _may(OTA_DT), _may(WA_DT)
	if not (may_ota or may_wa):
		frappe.throw(_("Not permitted - needs permission to answer guest messages."), frappe.PermissionError)
	ctx = _context(property, reservation, guest)
	channels = ([_public(_ota(ctx))] if may_ota else []) + ([_public(_whatsapp(ctx))] if may_wa else []) + \
		([_email(ctx)] if may_ota else [])
	g = ctx.guest
	return {
		"reservation": ctx.reservation.name if ctx.reservation else None,
		"guest": g.name if g else None,
		"guest_name": (g.full_name if g else None) or (ctx.reservation.guest_name if ctx.reservation else "") or "",
		"language": ctx.language,
		"suggested": next((c["channel"] for c in channels if c["available"]), None),
		"channels": channels,
	}


# ---------------------------------------------------------------------------
# Sending
# ---------------------------------------------------------------------------


def _text(text: str | None) -> str:
	text = (text or "").strip()
	if not text:
		frappe.throw(_("Nothing to send."))
	return text


@frappe.whitelist(methods=["POST"])
@require_perm(OTA_DT, PERM)
@retry_lost_race
def start_ota(property: str, reservation: str, text: str) -> dict:
	"""Write to the guest on their platform: into the booking's thread if it
	has one, else Channex opens one with this message. {"thread"}."""
	from kamra import channel_messages as cmsg
	from kamra.assistant_conversations import staff_replied
	from kamra.channels import channex
	text = _text(text)
	ctx = _context(property, reservation)
	with can_go_again():  # it may read Channex's list of conversations
		ota = _ota(ctx)
	if not ota["available"]:
		frappe.throw(ota["reason"])
	if ota["thread"]:
		cmsg.reply(property, ota["thread"], text)  # D-S430-3: the thread there is, not a second one
		return {"thread": ota["thread"]}
	conn = ota["_conn"]
	try:
		created = channex.send_booking_message(
			conn, ota["_booking"], cmsg.outgoing(property, ota["provider"], ctx.reservation.name, text))
	except channex.ChannexError as exc:
		if exc.status == 422 and not isinstance(exc, channex.ChannexRateLimited):
			frappe.throw(_("This platform does not let the hotel write on this booking. Use WhatsApp or email."))
		cmsg._channex_failure(exc, ota["provider"], sending=True)
	tid = str(created.get("thread_id") or "")
	try:
		channex._thread_path(tid)
	except ValueError:
		tid = ""  # an odd answer: the message went; the next pull indexes its thread
	at = cmsg._local(created.get("inserted_at")) or now_datetime()
	row = frappe.db.get_value(OTA_DT, tid, ["property"], as_dict=True) if tid else None
	if row and row.property == property:  # another tab started it a moment ago: as reply does
		frappe.db.set_value(OTA_DT, tid, cmsg.sent_values(tid, created))
	elif tid and not row and frappe.db.exists(OTA_DT, {"connection": conn.name}):
		# the index is running (its quiet first pass is behind it): the thread enters it now, as
		# already told of, so the next pull neither rings nor makes a second row. With an empty
		# index, the pull below is that quiet first pass and takes this thread in with the rest.
		frappe.get_doc({"doctype": OTA_DT, "thread_id": tid, "property": property, "connection": conn.name,
		                "provider": ota["provider"], "reservation": ctx.reservation.name,
		                "channex_booking_id": ota["_booking"], "message_count": 1, "notified_count": 1,
		                "last_sender": "property", "last_message_at": at}).insert(ignore_permissions=True)
	frappe.cache.delete_value(cmsg._LIVE.format(connection=conn.name))
	if tid:
		staff_replied(property, "ota", tid, source="kamra", at=at, text=text)  # the assistant steps back 24 h
	# the pull, once this row is committed (before, it could insert the same thread itself)
	frappe.enqueue("kamra.channel_messages.pull_messages", queue="short", connection=conn.name,
	               job_id=cmsg.JOB.format(connection=conn.name), deduplicate=True, enqueue_after_commit=True)
	return {"thread": tid or None}


@frappe.whitelist(methods=["POST"])
@require_perm(WA_DT, PERM)
@retry_lost_race
def start_whatsapp(property: str, text: str, reservation: str | None = None, guest: str | None = None) -> dict:
	"""Write to the guest on WhatsApp: free text inside their 24-hour window;
	past it, the conversation-start template about their booking. Without
	either, nothing goes to Meta. {"number", "via"}."""
	from kamra import whatsapp
	from kamra.assistant_conversations import staff_replied
	text = _text(text)
	ctx = _context(property, reservation, guest)
	wa = _whatsapp(ctx)
	if not wa["available"]:
		frappe.throw(wa["reason"])
	number = wa["number"]
	who = {"guest": ctx.guest.name if ctx.guest else None,
	       "reservation": ctx.reservation.name if ctx.reservation else None}
	if wa["via"] == "text":
		out = whatsapp.send_text(property, number, text, **who)
	else:
		body = " ".join(text.split())  # Meta refuses line breaks in a template parameter
		if len(body) > MAX_TEXT:
			frappe.throw(_("Too long for the template (max {0} characters).").format(MAX_TEXT))
		out = whatsapp.send_template(property, number, wa["_template"], wa["_args"] + [body],
		                             lang=wa["_lang"], **who)
	if not out.get("sent"):
		# the detail is Meta's refusal in words
		frappe.throw(_("WhatsApp did not accept the message: {0}").format(out.get("detail") or out.get("reason")))
	staff_replied(property, "whatsapp", number, source="kamra", text=text)  # the assistant steps back 24 h
	return {"number": number, "via": wa["via"]}


def paragraphs_html(text: str) -> str:
	"""The desk's text as HTML: escaped, a <p> per paragraph, its line breaks as <br>."""
	parts = [p.strip() for p in re.split(r"\n\s*\n", str(text or "").replace("\r\n", "\n")) if p.strip()]
	return "".join(f"<p>{escape(p).replace(chr(10), '<br>')}</p>" for p in parts)


@frappe.whitelist(methods=["POST"])
@require_perm(OTA_DT, PERM)
def start_email(property: str, text: str, reservation: str | None = None, guest: str | None = None) -> dict:
	"""Email the guest of the booking (or the guest): Kamra's plain email,
	which an app may replace with its own. {"sent_to"}."""
	text = _text(text)
	ctx = _context(property, reservation, guest)
	email = _email(ctx)
	if not email["available"]:
		frappe.throw(email["reason"])
	res = ctx.reservation  # from the profile, the reference stay (D-S430-4); none: under the guest
	ref = ("Reservation", res.name) if res else ("Guest", ctx.guest.name)
	try:
		frappe.sendmail(recipients=[email["to"]],
		                subject=_("Message from {0}", lang=kept_lang()).format(ctx.prop.property_name or property),
		                message=paragraphs_html(text), reference_doctype=ref[0], reference_name=ref[1])
	except Exception as exc:
		# no traceback: neither the address nor the text (HR-21)
		frappe.log_error(title="Guest contact email not sent", message=type(exc).__name__,
		                 reference_doctype=ref[0], reference_name=ref[1])
		frappe.throw(_("The email could not be sent: try again in a moment."))
	return {"sent_to": email["to"]}
