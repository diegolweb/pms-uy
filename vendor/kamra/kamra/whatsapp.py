"""WhatsApp over Meta's Cloud API - bring your own number, no gateway.

The open-source half of Kamra's WhatsApp story (the managed gateway and
the HeyKoala AI concierge are connected services). A hotel creates a
Channel Provider Connection with provider "Meta Business":

    external_account_id -> the Cloud API phone number ID
    credentials         -> the permanent access token (Password field)
    webhook_secret      -> the webhook verify token you choose
    tpl_*               -> names of templates approved in Meta Business
                           Manager (WhatsApp requires a template to
                           initiate; free-form replies are allowed inside
                           the 24-hour session a guest opens by writing)

Every send and every inbound guest message is logged as a WhatsApp
Message row, so the desk sees one thread per guest. Inbound messages
from in-house guests raise a Service Ticket - the same queue the desk
already works.

Design notes: sends are best-effort and never block or fail the calling
flow (a booking must not fail because Meta is down); notify_* helpers
are enqueued from controllers only when an active connection exists, so
sites without WhatsApp pay zero overhead. All Meta round trips go
through _post_graph so the eval harness can intercept them.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re

import frappe
from frappe import _

from kamra import chat_images, whatsapp_changes
from kamra.authz import require_perm
from kamra.lost_race import once, retry_lost_race
from kamra.panel_language import kept_lang, kept_language
from kamra.realtime import messages_changed

# latest with a published changelog on 2026-12-01; v19.0 expired 2026-05-21
GRAPH_VERSION = "v26.0"
GRAPH_BASE = f"https://graph.facebook.com/{GRAPH_VERSION}"

# A business-scoped user id: what Meta sends instead of the phone number of a
# guest who turned on a WhatsApp username (US.13491208655302741918; the
# parent's, US.ENT.…)
BSUID_RE = re.compile(r"^[A-Z]{2}\.(?:ENT\.)?[A-Za-z0-9]+$")

# Meta's message type -> WhatsApp Message.message_type
WA_TYPES = {"text": "Text", "audio": "Audio", "voice": "Audio", "image": "Image",
            "sticker": "Image", "document": "Document", "location": "Location",
            "video": "Video"}

# a message whose media Meta keeps for us to fetch: its id is stored (only a
# guest's voice note is served today, to the desk and the assistant)
MEDIA_TYPES = ("audio", "voice", "image", "video", "document", "sticker")
MEDIA_MAX_BYTES = 16 * 1024 * 1024  # WhatsApp's own limit for audio
MEDIA_DAYS = 7  # how long Meta keeps a received media
# the mime of an audio -> the extension of its file
AUDIO_EXTENSIONS = {"audio/ogg": ".ogg", "audio/mpeg": ".mp3", "audio/mp4": ".m4a", "audio/aac": ".aac",
                    "audio/amr": ".amr"}


MAX_CONTENT = 4096  # the longest text WhatsApp takes
THREAD_MESSAGES = 200  # what the desk sees of a conversation: the latest
THREADS = 500  # conversations in the desk's list, besides the ones that wait


class MediaGone(frappe.ValidationError):
	"""Meta no longer has the media (past its 7 days, or deleted) (410)."""

	http_status_code = 410


class MediaTooLarge(frappe.ValidationError):
	"""The media is over MEDIA_MAX_BYTES (413)."""

	http_status_code = 413


def is_bsuid(value: str) -> bool:
	return bool(BSUID_RE.match(str(value or "")))


def _recipient(to: str) -> dict:
	"""A send's addressee: a phone number goes in "to", a BSUID in "recipient"."""
	return {"recipient": to} if is_bsuid(to) else {"to": to}


def _wa_type(meta_type) -> str:
	return WA_TYPES.get(str(meta_type or "").lower(), "Other")


def _body(msg: dict) -> str:
	"""The text a message shows in the thread: its text, the caption of a
	photo, video or document, or else Meta's word for its type."""
	return whatsapp_changes.words_of(msg) or str(msg.get("type") or "")


# what the desk's request says of a message without words, by Meta's type (translated where used)
PHRASES = {"image": "Image", "sticker": "Sticker", "audio": "Voice note", "voice": "Voice note", "video": "Video",
           "document": "Attached document", "location": "Location", "contacts": "Shared a contact",
           "order": "Sent an order from the catalog", "button": "Answered with a button",
           "interactive": "Answered with a button", "system": "WhatsApp notice",
           "edit": "Edited a message; the new text was not saved"}


def _in_words(msg: dict, text: str) -> str:
	"""`text`, or a phrase for the message that has none: never Meta's word."""
	kind = str(msg.get("type") or "").lower()
	return text if text and (kind == "text" or text != msg.get("type")) else _(
		PHRASES.get(kind, "A message that can only be seen on the hotel's phone"))


def _seen(property: str, meta_message_id: str) -> bool:
	"""Kamra already has this message: Meta retrying, or a send of its own."""
	if not meta_message_id:
		return False
	return bool(frappe.db.exists("WhatsApp Message",
	                             {"property": property, "meta_message_id": meta_message_id}))


def settle(property: str, number: str, until) -> int:
	"""The guest's messages up to `until` (the hotel's time) are answered, or
	need no answer. How many were waiting."""
	from kamra.assistant_conversations import _forms
	rows = frappe.get_all("WhatsApp Message", pluck="name", filters={
		"property": property, "direction": "Inbound", "answered": 0,
		"from_number": ("in", _forms(number) or [number]), "creation": ("<=", until)})
	if rows:
		frappe.db.set_value("WhatsApp Message", {"name": ("in", rows)}, "answered", 1, update_modified=False)
		messages_changed(property)
	return len(rows)


# a message that waits for the hotel, and the guest's number in it. «+598…» and «598…» are one
# guest: Meta stores a number without the plus, the desk may send with it (assistant_conversations._forms)
_WAITS = "direction = 'Inbound' AND answered = 0"
_NUMBER = "TRIM(LEADING '+' FROM CASE WHEN direction = 'Inbound' THEN from_number ELSE to_number END)"


# a conversation goes by its last message, and by the last reaction while it stands: one taken away, replaced, refused or
# of a message deleted since is not the last thing that happened, nor is a deletion. `m`: the row
_LISTED = """NOT (IFNULL(m.message_type, '') = 'Deleted' OR (IFNULL(m.message_type, '') = 'Reaction' AND (
	IFNULL(m.content, '') = '' OR m.status = 'Failed' OR EXISTS (
		SELECT 1 FROM `tabWhatsApp Message` AS n WHERE n.refers_to = m.refers_to AND n.property = m.property
		AND (n.message_type = 'Deleted' OR (n.message_type = 'Reaction' AND n.direction = m.direction
			AND n.status <> 'Failed' AND (n.creation > m.creation OR (n.creation = m.creation AND n.name > m.name))))))))"""


def count_unanswered(property: str) -> int:
	"""How many conversations of the desk's list (`threads`) wait for an answer."""
	return frappe.db.sql(  # nosemgrep: frappe-sql-format-injection -- values are parameterized; the interpolated text is a module constant
		f"""SELECT COUNT(DISTINCT NULLIF({_NUMBER}, '')) FROM `tabWhatsApp Message`
		WHERE property = %s AND {_WAITS}""", property)[0][0]


def desk_templates(property: str) -> set[str]:
	"""The templates that carry what a person at the desk wrote; any other
	(a confirmation, a check-in link) goes out on its own."""
	conn = _conn(property) or {}
	return {conn.get(f) for f in ("tpl_followup", "tpl_contact") if conn.get(f)}


def _at(timestamp):
	"""Meta's unix timestamp as the hotel's naive local time (now if absent)."""
	from kamra.assistant_conversations import _iso_unix
	from kamra.channel_messages import _local
	return _local(_iso_unix(timestamp))


def _conn(property: str):
	"""The active Meta Business WhatsApp connection for a property."""
	name = frappe.db.get_value(
		"Channel Provider Connection",
		{"property": property, "channel": "WhatsApp",
		 "provider": "Meta Business", "active": 1})
	return frappe.get_doc("Channel Provider Connection", name) if name else None


class GraphError(Exception):
	"""A call to Meta that did not go well: the HTTP `status` of its refusal (0: no answer), `phrase`, a sentence
	for the desk, and Meta's `code`, if it gave one."""

	def __init__(self, status: int, phrase: str, code: int | None = None):
		self.status, self.phrase, self.code = status, phrase, code
		super().__init__(phrase)


def _ask_graph(conn, path: str, *, timeout: int = 8, **request) -> dict:
	"""One POST to the connection's number at Meta (messages, media): its answer, or GraphError."""
	import requests

	token = conn.get_password("credentials", raise_exception=False)
	if not (token and conn.external_account_id):
		raise GraphError(400, "connection missing token or phone number ID")
	try:
		res = requests.post(
			f"{GRAPH_BASE}/{conn.external_account_id}/{path}",
			headers={"Authorization": f"Bearer {token}"},
			timeout=timeout, **request,
		)
	except Exception:
		# never str(exc): a network error can carry the URL
		raise GraphError(0, _("Could not reach WhatsApp. Try again in a moment.")) from None
	if not 200 <= res.status_code < 300:
		# a sentence for the desk; Meta's body is not kept (it can quote the message)
		raise GraphError(res.status_code, _meta_detail(res.status_code, res.text), _meta_code(res.text))
	try:
		return res.json()
	except Exception:
		return {}


def _message_id(answer) -> str:
	try:
		return answer["messages"][0]["id"]
	except Exception:
		return ""  # Graph can succeed without a message id; delivery still counts


def _post_graph(conn, payload: dict) -> tuple[bool, str]:
	"""One Meta Cloud API message. Split out so tests can intercept."""
	try:
		return True, _message_id(_ask_graph(conn, "messages", json=payload))
	except GraphError as exc:
		refused = payload.get("type") == "reaction" and exc.code == NOT_FOR_A_REACTION
		return False, _(REACTION_REFUSED) if refused else exc.phrase


# Meta's code for a value it does not take: of a reaction, the message it is for
NOT_FOR_A_REACTION = 131009
REACTION_REFUSED = "WhatsApp does not allow a reaction to this message: it is over 30 days old or was deleted."

# Meta's error code -> what it means for the desk, in words (translated where used)
META_ERRORS: dict[int, str] = {
	131030: "Meta does not allow writing to this number: the test number only writes to the numbers on its "
	        "list. Add it in Meta or use the hotel's real number.",
	131047: "More than 24 hours have passed since the guest last wrote: WhatsApp only allows a template until "
	        "they write again.",
	131026: "WhatsApp could not deliver it: the number may not have WhatsApp or may use an old version.",
	131048: "WhatsApp is limiting this number's messages for spam: wait before writing again.",
	131049: "Meta held back this marketing message so as not to overload the user.",
	131056: "Too many messages to the same number in a short time: wait a moment.",
	131053: "WhatsApp could not process the file.",
	131042: "There is a problem with the WhatsApp payment method: check it in Meta.",
	190: "The WhatsApp access permission has expired: reconnect WhatsApp in Kamra.",
	100: "WhatsApp rejected the request (a value is not valid).",
}


def _meta_code(body) -> int | None:
	"""error.code of a Graph error body, or None (not JSON, no code)."""
	try:
		data = json.loads(body or "")
	except (TypeError, ValueError):
		return None
	error = data.get("error") if isinstance(data, dict) else None
	code = error.get("code") if isinstance(error, dict) else None
	try:
		return int(code) if code is not None and not isinstance(code, bool) else None
	except (TypeError, ValueError):
		return None


def meta_error(status: int, body: str) -> tuple[int | None, str]:
	"""Meta's code in a refused call and a sentence the desk understands:
	the known codes in words, an unknown one by its number, none by the
	HTTP status. Pure: no network, nothing of the body but the code."""
	code = _meta_code(body)
	if code is None:
		return None, _("WhatsApp did not accept the message (HTTP {0}).").format(status)
	if code in META_ERRORS:
		return code, _(META_ERRORS[code])
	return code, _("WhatsApp did not accept the message (code {0}).").format(code)


def _meta_detail(status, body) -> str:
	"""The sentence for a refused call, with Meta's code when it is one we explain."""
	code, phrase = meta_error(status, body)
	return f"{phrase} (Meta {code})" if code in META_ERRORS else phrase


def _get_graph(conn, url: str, *, stream: bool = False, timeout: int = 8):
	"""One GET to Meta with the connection's token: a media's details, then
	its bytes. Split out so tests can intercept (like _post_graph)."""
	import requests

	token = conn.get_password("credentials", raise_exception=False)
	return requests.get(url, headers={"Authorization": f"Bearer {token}"}, stream=stream, timeout=timeout)


def _unreachable():
	from kamra.assistant_conversations import AssistantChannelError
	frappe.throw(_("Could not reach WhatsApp. Try again in a moment."), AssistantChannelError)


def _media_gone(image: bool = False):
	frappe.throw(_("The photo is no longer on WhatsApp: see it on the phone.") if image else
	             _("The audio is no longer on WhatsApp: listen to it on the phone."), MediaGone)


def _media_too_large(image: bool = False):
	frappe.throw(_("The photo is over 16 MB: see it on the phone.") if image else
	             _("The audio is over 16 MB: listen to it on the phone."), MediaTooLarge)


def _is_meta_url(url) -> bool:
	"""An https address of Meta's: the download carries the hotel's token."""
	from urllib.parse import urlsplit
	try:
		parts = urlsplit(str(url or ""))
		host = (parts.hostname or "").lower()
	except ValueError:
		return False
	return parts.scheme == "https" and host.endswith((".fbsbx.com", ".facebook.com", ".whatsapp.net"))


def fetch_media(conn, media_id: str, image: bool = False) -> tuple[bytes, str]:
	"""A received media's bytes and mime, from Meta, on the fly (nothing is
	stored; `image`: what is missing is a photo, not an audio): its details (the download URL lives 5 minutes), then the file,
	read up to MEDIA_MAX_BYTES. MediaGone (410) if Meta no longer has it,
	MediaTooLarge (413) past 16 MB, AssistantChannelError (502) otherwise."""
	import requests

	from kamra.assistant_conversations import AssistantChannelError
	if not (conn and media_id and conn.get_password("credentials", raise_exception=False)):
		_unreachable()
	if not re.fullmatch(r"[0-9]+", str(media_id)):
		_media_gone(image)  # not one of Meta's ids: never part of the address the token goes to
	try:
		res = _get_graph(conn, f"{GRAPH_BASE}/{media_id}")
	except requests.RequestException:
		_unreachable()
	if res.status_code == 404 or (res.status_code == 400 and _meta_code(res.text) == 100):
		_media_gone(image)
	if not 200 <= res.status_code < 300:
		frappe.throw(_meta_detail(res.status_code, res.text), AssistantChannelError)
	try:
		info = res.json()
	except ValueError:
		info = None
	if not isinstance(info, dict) or not _is_meta_url(info.get("url")):
		frappe.throw(_("WhatsApp did not accept the message (HTTP {0}).").format(res.status_code),
		             AssistantChannelError)
	try:
		size = int(info.get("file_size") or 0)
	except (TypeError, ValueError):
		size = 0
	if size > MEDIA_MAX_BYTES:
		_media_too_large(image)
	try:
		res = _get_graph(conn, str(info["url"]), stream=True, timeout=20)
		try:
			if res.status_code == 404:
				_media_gone(image)
			if not 200 <= res.status_code < 300:
				frappe.throw(_("WhatsApp did not accept the message (HTTP {0}).").format(res.status_code),
				             AssistantChannelError)
			data = bytearray()
			for chunk in res.iter_content(chunk_size=64 * 1024):
				data += chunk
				if len(data) > MEDIA_MAX_BYTES:
					_media_too_large(image)
		finally:
			res.close()
	except requests.RequestException:
		_unreachable()
	mime = str(info.get("mime_type") or "").split(";")[0].strip().lower()
	return bytes(data), mime


def media_live(media_id, creation) -> bool:
	"""Meta still keeps it: an id, received less than MEDIA_DAYS days ago."""
	from frappe.utils import add_days, get_datetime, now_datetime
	return bool(media_id) and bool(creation) and \
		get_datetime(creation) > add_days(now_datetime(), -MEDIA_DAYS)


def _serve_media(row) -> None:
	"""Hand a stored voice note over as the response, fetched from Meta now;
	410 past its 7 days. Only an audio mime plays inline on Kamra's origin:
	anything else Meta names goes as a plain download."""
	if not media_live(row.media_id, row.creation):
		_media_gone()
	data, mime = fetch_media(_conn(row.property), row.media_id)
	audio = mime in AUDIO_EXTENSIONS
	frappe.local.response.update({
		"type": "download",
		"filename": f"audio-{row.name}{AUDIO_EXTENSIONS.get(mime, '')}",
		"filecontent": data,
		"content_type": mime if audio else "application/octet-stream",
		"display_content_as": "inline" if audio else "attachment",
	})


# --- photos: a copy stays with the message (Meta keeps them a week) ----------


def _is_image(meta_type) -> bool:
	return _wa_type(meta_type) == "Image"


def _image_viewable(row) -> bool:
	"""Kept, or Meta still has it. By `modified` and not by `creation`: a photo of the history keeps its own time, up to
	two weeks before Meta gave us its id."""
	return bool(row.media_file) or media_live(row.media_id, row.modified)


def _image(name: str) -> bytes:
	"""The photo of a message: its copy, or Meta's, which is copied on the way. MediaGone and the rest of fetch_media's
	errors. Saves (commits) by itself: a GET and a background job, never in the middle of something else."""
	row = frappe.db.get_value("WhatsApp Message", name,
	                          ["name", "property", "media_id", "media_file", "modified"], as_dict=True)
	if row.media_file:
		kept = frappe.db.get_value("File", {"file_url": row.media_file, "attached_to_doctype": "WhatsApp Message",
		                                    "attached_to_name": name})
		try:
			if kept:
				return frappe.get_doc("File", kept).get_content()
		except OSError:
			pass  # not on the disk
	if not media_live(row.media_id, row.modified):
		_media_gone(image=True)
	conn = _conn(row.property)
	frappe.db.commit()  # nosemgrep: frappe-manual-commit -- ends the read: Meta takes seconds, and the row may change
	try:
		image = chat_images.clean(fetch_media(conn, row.media_id, image=True)[0])
	except (MediaGone, MediaTooLarge, chat_images.NotAnImage) as exc:
		# there will never be one: nobody asks Meta for it again
		frappe.db.set_value("WhatsApp Message", {"name": name, "media_id": row.media_id}, "media_id", "",
		                    update_modified=False)
		frappe.db.commit()  # nosemgrep: frappe-manual-commit -- what follows is an error, and this stays
		if isinstance(exc, chat_images.NotAnImage):
			frappe.clear_last_message()
			frappe.throw(_("This photo cannot be shown here: see it on the phone."), chat_images.NotAnImage)
		raise
	try:
		now = frappe.db.get_value("WhatsApp Message", name, ["media_id", "media_file"], as_dict=True, for_update=True)
		# not if somebody else copied it meanwhile, or the guest was erased
		if now and now.media_id == row.media_id and (not now.media_file or now.media_file == row.media_file):
			_keep_image(name, image)
		frappe.db.commit()  # nosemgrep: frappe-manual-commit -- a GET saves nothing by itself
	except Exception:
		frappe.db.rollback()  # it is seen all the same; the hourly pass copies it
		_log_not_kept(name)
	return image


def _keep_image(name: str, image: bytes) -> None:
	"""The photo of a message (clean, chat_images), in a private file that hangs from it: who may open the conversation
	may open it (authz.file_has_permission). By its content, never by the address of another photo with the same bytes,
	which who Meta calls as may not open (authz.GuestFiles): the same picture sent twice was refused the first time."""
	kept = frappe.get_doc({
		"doctype": "File", "file_name": f"whatsapp-{name}.jpg", "content": image, "is_private": 1,
		"attached_to_doctype": "WhatsApp Message", "attached_to_name": name, "attached_to_field": "media_file",
	}).insert(ignore_permissions=True)
	frappe.db.set_value("WhatsApp Message", name, "media_file", kept.file_url, update_modified=False)


def _log_not_kept(name: str) -> None:
	from kamra.privacy import guest_traceback
	frappe.log_error(title=f"WhatsApp photo not kept ({name})", message=guest_traceback(("WhatsApp Message", name)))


def keep_images(messages: list[str]) -> list[str]:
	"""Background job: copy the photos of these messages. The ones it could not are left for the hourly pass; returned."""
	from kamra.assistant_conversations import AssistantChannelError
	left = []
	for name in messages:
		try:
			_image(name)
		except (MediaGone, MediaTooLarge, chat_images.NotAnImage):
			pass  # there is none to keep
		except AssistantChannelError:
			left.append(name)
		except Exception:
			frappe.db.rollback()
			_log_not_kept(name)
			left.append(name)
		frappe.clear_messages()
	return left


IMAGES_PER_PASS = 50
FAILED_IN_A_ROW = 3  # Meta is not answering for this hotel: its turn is over


def keep_missed_images() -> int:
	"""Every hour: the photos of the last days with no copy yet, in any order. How many it asked for."""
	import random
	from collections import Counter

	from frappe.utils import add_days, now_datetime
	rows = frappe.get_all("WhatsApp Message", fields=["name", "property"], filters={
		"message_type": "Image", "media_id": ("is", "set"), "media_file": ("is", "not set"),
		"modified": (">", add_days(now_datetime(), -MEDIA_DAYS))}, order_by="modified asc")
	random.shuffle(rows)  # the ones that always fail do not keep the turn of the rest
	asked, failed = 0, Counter()
	for row in rows:
		if asked == IMAGES_PER_PASS:
			break
		if failed[row.property] == FAILED_IN_A_ROW:
			continue
		asked += 1
		failed[row.property] = failed[row.property] + 1 if keep_images([row.name]) else 0
	return asked


def _keep_later(messages: list[str]) -> None:
	if messages:
		frappe.enqueue("kamra.whatsapp.keep_images", queue="short", enqueue_after_commit=True, messages=messages)


def _serve_image(name: str) -> None:
	image = _image(name)
	chat_images.serve(image, f"photo-{name}.jpg", chat_images.mime_of(image))


def without_checkin_link(text: str | None) -> str:
	"""The message as it is kept: the pre-check-in link opens the booking without
	a login and more people read the messages than may send it."""
	return re.sub(r"(/checkin/)[\w-]{16,}", r"\1…", text or "")


def _log(property, conn, direction, to_number, from_number, message_type,
         content, template_name=None, guest=None, reservation=None,
         status="Queued", meta_message_id=None, error=None, at=None,
         media_id=None, media_mime=None, answered=0, refers_to=None) -> str:
	doc = frappe.get_doc({
		"doctype": "WhatsApp Message",
		"property": property,
		"connection": conn.name if conn else None,
		"direction": direction,
		"to_number": to_number,
		"from_number": from_number,
		"message_type": message_type,
		"template_name": template_name,
		"content": without_checkin_link(content)[:MAX_CONTENT],
		"guest": guest,
		"reservation": reservation,
		"status": status,
		"meta_message_id": meta_message_id,
		"refers_to": refers_to,
		"error": error,
		"media_id": media_id,
		"media_mime": media_mime,
		"answered": answered,
	})
	doc.insert(ignore_permissions=True)
	if at:  # a message from before now (an echo, the history): its own time
		frappe.db.set_value("WhatsApp Message", doc.name, {"creation": at, "modified": at},
		                    update_modified=False)
	if direction == "Inbound" and not answered:
		messages_changed(property)
	return doc.name


def send_text(property: str, to: str, body: str, *,
              guest=None, reservation=None) -> dict:
	"""Free-form session message (valid inside a guest's 24h window)."""
	conn = _conn(property)
	if not conn:
		return {"sent": False, "reason": "no_meta_connection"}
	payload = {"messaging_product": "whatsapp", **_recipient(to),
	           "type": "text", "text": {"body": body[:4000]}}
	ok, detail = once(("whatsapp", property, to), lambda: _post_graph(conn, payload))
	_log(property, conn, "Outbound", to, conn.phone_number, "Text", body,
	     guest=guest, reservation=reservation,
	     status="Sent" if ok else "Failed",
	     meta_message_id=detail if ok else None,
	     error=None if ok else detail)
	return {"sent": ok, "detail": detail}


def send_template(property: str, to: str, template: str, args: list, *,
                  guest=None, reservation=None, lang=None,
                  marketing: bool = False) -> dict:
	"""Template message - the only way WhatsApp lets a business initiate.

	marketing=True marks a promotional template (Meta category MARKETING):
	it goes only to a guest who opted in. Service templates (booking,
	check-in link, payment) are unaffected."""
	if marketing and not frappe.db.get_value(
			"Guest", guest or {"phone": ("in", [to, f"+{to}"])}, "marketing_consent"):
		return {"sent": False, "reason": "no_marketing_consent"}
	conn = _conn(property)
	if not conn:
		return {"sent": False, "reason": "no_meta_connection"}
	payload = {
		"messaging_product": "whatsapp", **_recipient(to), "type": "template",
		"template": {
			"name": template,
			"language": {"code": lang or conn.get("meta_language") or "en"},
			"components": [{
				"type": "body",
				"parameters": [{"type": "text", "text": str(a)} for a in args],
			}] if args else [],
		},
	}
	ok, detail = once(("whatsapp", property, to), lambda: _post_graph(conn, payload))
	_log(property, conn, "Outbound", to, conn.phone_number, "Template",
	     " · ".join(str(a) for a in args), template_name=template,
	     guest=guest, reservation=reservation,
	     status="Sent" if ok else "Failed",
	     meta_message_id=detail if ok else None,
	     error=None if ok else detail)
	return {"sent": ok, "detail": detail}


# ---------------------------------------------------------------------------
# Guest-journey notifications (best-effort, enqueued from controllers)
# ---------------------------------------------------------------------------


def has_connection(property: str) -> bool:
	return bool(frappe.db.exists(
		"Channel Provider Connection",
		{"property": property, "channel": "WhatsApp",
		 "provider": "Meta Business", "active": 1}))


def _another_room_of_a_web_booking(res) -> bool:
	"""A room, not the main one, of a web booking of several rooms
	(public_api.book_rooms): the guest made one booking and is told once, by its
	main room. Sent after commit, when the group already has its main room."""
	group = res.get("group_booking")
	if not group or res.get("source") != "Website":
		return False
	main = frappe.db.get_value("Group Booking", group, "master_reservation")
	return bool(main) and main != res.name and frappe.db.get_value("Reservation", main, "source") == "Website"


def notify_booking_confirmed(reservation: str) -> dict:
	"""Booking confirmation template + the self check-in link.

	Template args (design your Meta template around them):
	    {{1}} guest name  {{2}} property  {{3}} check-in  {{4}} check-out
	"""
	res = frappe.get_doc("Reservation", reservation)
	conn = _conn(res.property)
	if not conn:
		return {"sent": False, "reason": "no_meta_connection"}
	if _another_room_of_a_web_booking(res):
		return {"sent": False, "reason": "main_room_tells"}
	phone = frappe.db.get_value("Guest", res.guest, "phone")
	if not phone:
		return {"sent": False, "reason": "guest_has_no_phone"}
	template = conn.get("tpl_booking_confirmation")
	if not template:
		return {"sent": False, "reason": "no_template_configured"}
	prop_name = frappe.db.get_value("Property", res.property, "property_name")
	from kamra.guest_text import guest_date
	lang = conn.get("meta_language") or "en"  # the template's own language
	out = send_template(
		res.property, phone, template,
		[res.guest_name or "Guest", prop_name or res.property,
		 guest_date(res.check_in_date, lang), guest_date(res.check_out_date, lang)],
		guest=res.guest, reservation=res.name)
	# follow with the self check-in link when that template exists too
	tpl_pre = conn.get("tpl_precheckin")
	if out.get("sent") and tpl_pre and res.get("precheckin_token"):
		link = f"{frappe.utils.get_url()}/kamra/checkin/{res.precheckin_token}"
		send_template(res.property, phone, tpl_pre,
		              [res.guest_name or "Guest", link],
		              guest=res.guest, reservation=res.name)
	return out


# charges that are the stay itself, or not money the guest spent: no alert
NO_ALERT_CHARGES = {"Room", "Meal Plan", "Room Levy", "Extra Guests", "Discount",
                    "Allowance", "Opening Balance"}
ROOM_CHARGE_ALERT_GAP = 600  # seconds: at most one alert per bill in this window


def queue_room_charge_alert(folio, charge) -> bool:
	"""After a charge is posted to a guest's bill (restaurant, laundry,
	minibar, the desk): queue a WhatsApp alert, sent after the posting
	commits. Off unless the property turns on room_charge_whatsapp and the
	connection names tpl_room_charge. Skips company and group bills, room
	nights (the night audit never comes here), zero and negative lines, and
	stays not in house; at most one alert per bill every 10 minutes (the
	next one carries the running balance), claimed when the job runs. Never raises: posting a charge
	must not fail over a message. True when queued."""
	try:
		charge = charge if isinstance(charge, dict) else charge.as_dict()
		if (folio.get("folio_type") or "Guest") not in ("Guest", "Extra") \
				or charge.get("charge_type") in NO_ALERT_CHARGES \
				or float(charge.get("amount") or 0) <= 0:
			return False
		from kamra.settings import get_setting
		if not get_setting(folio.property, "room_charge_whatsapp"):
			return False
		conn = _conn(folio.property)
		if not (conn and conn.get("tpl_room_charge")):
			return False
		reservation = charge.get("reservation") or folio.get("reservation")
		if not reservation or frappe.db.get_value(
				"Reservation", reservation, "status") != "Checked In":
			return False
		# the 10-minute throttle is claimed by the job, after the posting
		# commits: a rolled-back posting never uses up the window
		frappe.enqueue("kamra.whatsapp.send_room_charge_alert", queue="short",
		               enqueue_after_commit=True, folio=folio.name,
		               reservation=reservation,
		               amount=float(charge.get("total") or 0) or float(charge.get("amount") or 0),
		               description=charge.get("description") or charge.get("charge_type") or "")
		return True
	except Exception:
		from kamra.privacy import guest_traceback
		frappe.log_error(title="WhatsApp room charge alert not queued",
		                 message=guest_traceback(("Folio", folio.get("name"))))
		return False


def send_room_charge_alert(folio: str, reservation: str, amount: float,
                           description: str) -> dict:
	"""The queued half of queue_room_charge_alert. Template args:
	    {{1}} guest name  {{2}} amount  {{3}} what and where  {{4}} balance"""
	cache = frappe.cache()
	# ponytail: throttle, not batch - a charge inside the window shows up
	# only in the next alert's balance
	if not cache.set(cache.make_key(f"kamra_wa_room_charge:{folio}"), 1,
	                 nx=True, ex=ROOM_CHARGE_ALERT_GAP):
		return {"sent": False, "reason": "throttled"}
	f = frappe.db.get_value("Folio", folio, ["property", "guest", "balance"], as_dict=True)
	res = frappe.db.get_value("Reservation", reservation, ["guest", "guest_name"], as_dict=True)
	if not (f and res):
		return {"sent": False, "reason": "gone"}
	guest = f.guest or res.guest
	phone = frappe.db.get_value("Guest", guest, "phone") if guest else None
	if not phone:
		return {"sent": False, "reason": "guest_has_no_phone"}
	conn = _conn(f.property)
	if not (conn and conn.get("tpl_room_charge")):
		return {"sent": False, "reason": "no_template_configured"}
	from kamra.localization import money_text
	with kept_language():
		return send_template(
			f.property, phone, conn.tpl_room_charge,
			[res.guest_name or "Guest", money_text(f.property, amount, short=True),
			 (description or "")[:120], money_text(f.property, f.balance, short=True)],
			guest=guest, reservation=reservation)


@frappe.whitelist()
def send_payment_request(reservation: str, amount, note: str = "") -> dict:
	"""Desk-triggered: ask the guest for an advance/balance over WhatsApp.

	Template args: {{1}} guest name  {{2}} amount  {{3}} note/link.
	"""
	from kamra.authz import assert_record_access

	frappe.only_for(("Front Desk", "Finance", "Hotel Admin",
	                 "System Manager", "Administrator"))
	assert_record_access("Reservation", reservation)
	res = frappe.get_doc("Reservation", reservation)
	conn = _conn(res.property)
	if not conn or not conn.get("tpl_payment_request"):
		frappe.throw(_("No WhatsApp payment template configured for this "
		             "property. Set it on the Meta Business connection."))
	phone = frappe.db.get_value("Guest", res.guest, "phone")
	if not phone:
		frappe.throw(_("This guest has no phone number on file."))
	# the guest is never asked for what the platform's virtual card pays, nor for more than is
	# left to pay, nor for what the desk took outside the bills (Caja Mayor): as the page's link
	from kamra.api import _check_link_amount, _guest_link_amount, _left_for_a_link
	left = _left_for_a_link(res)
	_guest_link_amount(res.name, left, frappe.utils.flt(amount))
	_check_link_amount(res.property, left, frappe.utils.flt(amount))
	link = None if note else _payment_link(res, amount)
	from kamra.guest_text import guest_money
	from kamra.ledger import home_currency
	asked = guest_money(amount, home_currency(res.property), conn.get("meta_language") or "en")
	out = send_template(
		res.property, phone, conn.tpl_payment_request,
		[res.guest_name or "Guest", asked, note or link or "at the front desk"],
		guest=res.guest, reservation=res.name)
	if link:
		out["payment_link"] = link
	# the guest's time to pay counts only from a message that went out
	if link and out.get("sent"):
		from kamra.payments import link_sent
		link_sent(frappe.db.get_value("Folio", {"reservation": res.name, "folio_type": "Guest",
		                                        "status": "Open"}, "payment_link_id"))
	return out


def _payment_link(res, amount) -> str | None:
	"""A pay-online link for the guest's open bill, so the message carries
	it without the desk copying one in. None where the property has no
	payment gateway (the guest is asked to pay at the desk instead)."""
	folio = frappe.db.get_value("Folio", {"reservation": res.name, "folio_type": "Guest",
	                                      "status": "Open"}, "name")
	if not folio:
		return None
	# a test-mode gateway makes a fake link a guest cannot pay
	if frappe.db.get_value("Payment Gateway Settings",
	                       {"property": res.property, "enabled": 1}, "test_mode"):
		return None
	try:
		from kamra.payments import create_payment_link
		return (create_payment_link(folio, amount) or {}).get("url")
	except frappe.ValidationError:
		# no gateway here: the guest is asked to pay at the desk
		frappe.clear_messages()
		return None
	except Exception:
		# the gateway is down: the message still goes, with the desk wording
		from kamra.privacy import guest_traceback
		frappe.log_error(title="WhatsApp payment link failed", message=guest_traceback(res))
		frappe.clear_messages()
		return None


@frappe.whitelist(methods=["POST"])
@require_perm("Guest", "handle_guests", scope={"guest": "Guest"})
def send_marketing(property: str, guest: str, template: str, args=None) -> dict:
	"""A promotional template to one guest, refused without their consent."""
	if isinstance(args, str):
		args = frappe.parse_json(args)
	phone = frappe.db.get_value("Guest", guest, "phone")
	if not phone:
		frappe.throw(_("This guest has no phone number on file."))
	out = send_template(property, phone, template, args or [], guest=guest, marketing=True)
	if out.get("reason") == "no_marketing_consent":
		frappe.throw(_("This guest has not agreed to marketing messages."),
		             frappe.PermissionError)
	return out


# Whole-message reply keywords and the language to confirm in
OPT_OUT_WORDS = {"stop": "en", "unsubscribe": "en", "baja": "es", "alto": "es",
                 "إلغاء": "ar", "الغاء": "ar", "توقف": "ar", "parar": "pt", "sair": "pt"}
OPT_IN_WORDS = {"start": "en"}
# also the answer to a question of the hotel's ("alta o baja?"): they withdraw the consent, as
# promised, but the desk gets the message too unless it answers a template
COMMON_WORDS = {"baja", "alto"}


def _consent_keyword(conn, number: str, text: str) -> bool:
	"""STOP-style replies withdraw marketing consent, START grants it. The
	guest gets one confirmation when it changed. True = it was a keyword."""
	from kamra.privacy import set_marketing_consent

	word = " ".join(text.split()).strip(".!¡?¿ ").casefold()
	lang = OPT_IN_WORDS.get(word) or OPT_OUT_WORDS.get(word)
	if not lang:
		return False
	opt_in = word in OPT_IN_WORDS
	from kamra.assistant_conversations import _forms
	from kamra.phone import guests_with
	said = frappe.get_all("WhatsApp Message", filters={
		"property": conn.property, "direction": "Outbound", "to_number": ("in", _forms(number) or [number]),
		"message_type": ("not in", whatsapp_changes.EVENTS)}, pluck="message_type", order_by="creation desc", limit=1)
	changed = [g for g in ([] if is_bsuid(number) else guests_with(f"+{number.lstrip('+')}", conn.property))
	           if set_marketing_consent(g, opt_in, "WhatsApp Keyword", conn.property)]
	if changed:
		hotel = frappe.db.get_value("Property", conn.property, "property_name") or conn.property
		msg = _("You will get offers from {0} on WhatsApp. Reply STOP at any time to opt out.",
		        lang=lang) if opt_in else _(
			"You will no longer get offers from {0}. Booking and stay messages continue. "
			"Reply START to opt in again.", lang=lang)
		send_text(conn.property, number, msg.format(hotel), guest=changed[0])
	return word not in COMMON_WORDS or bool(changed and said == ["Template"])


# ---------------------------------------------------------------------------
# Inbound webhook (Meta calls this)
# ---------------------------------------------------------------------------


@frappe.whitelist(allow_guest=True)
def webhook(**kwargs):
	"""Meta Cloud API webhook: GET = verification, POST = notifications.

	Point Meta at /api/method/kamra.whatsapp.webhook and subscribe to
	messages, smb_message_echoes, history, smb_app_state_sync and
	account_update. The verify token is the site's kamra_whatsapp_verify_token
	(so Meta can check the URL before any number is connected) or a
	connection's webhook_secret.
	"""
	from werkzeug.wrappers import Response

	if frappe.request and frappe.request.method == "GET":
		token = frappe.form_dict.get("hub.verify_token")
		challenge = frappe.form_dict.get("hub.challenge") or ""
		if token and _verify_token_ok(token):
			return Response(challenge, status=200)
		return Response("verify token mismatch", status=403)

	raw = frappe.request.data or b"{}"
	signature = frappe.get_request_header("X-Hub-Signature-256") or ""
	# who calls, once and before any work: the body can name thousands of changes
	if not _signed_by_a_connection(raw, signature):
		return {"ok": True}
	body = {}
	try:
		body = json.loads(raw)
	except Exception:
		pass  # malformed webhook JSON: acknowledge and skip handling
	for entry in body.get("entry") or []:
		for change in entry.get("changes") or []:
			value = change.get("value") or {}
			field = change.get("field") or "messages"
			if not _signed_by_meta(value, raw, signature, waba_id=entry.get("id")):
				continue
			if field == "messages":
				_handle_inbound(value)
			elif field == "smb_message_echoes":
				_handle_echoes(value)
			elif field == "history":
				# one notification can carry thousands of messages: keep it, work it apart
				frappe.enqueue("kamra.whatsapp.import_history", queue="long", value=value)
			elif field == "account_update":
				_account_update(entry.get("id"), value)
			# smb_app_state_sync (the app's contacts): Kamra keeps its own guests
	return {"ok": True}


def _verify_token_ok(token: str) -> bool:
	site_token = frappe.conf.get("kamra_whatsapp_verify_token")
	if site_token and hmac.compare_digest(str(site_token), token):
		return True
	for name in frappe.get_all(
		"Channel Provider Connection",
		filters={"channel": "WhatsApp", "provider": "Meta Business", "active": 1},
		pluck="name"):
		secret = frappe.get_doc(
			"Channel Provider Connection", name
		).get_password("webhook_secret", raise_exception=False)
		if secret and hmac.compare_digest(secret, token):
			return True
	return False


def _connection_for(value: dict, waba_id: str | None = None) -> str | None:
	"""The active connection a notification is for: by its phone number id,
	or, when it has none (account_update), by the WhatsApp Business account."""
	where = {"channel": "WhatsApp", "provider": "Meta Business", "active": 1}
	phone_id = ((value.get("metadata") or {}).get("phone_number_id") or "")
	if phone_id:
		return frappe.db.get_value("Channel Provider Connection",
		                           {**where, "external_account_id": phone_id})
	if waba_id:
		return frappe.db.get_value("Channel Provider Connection", {**where, "waba_id": waba_id})
	return None


def _signed_by_a_connection(raw: bytes, signature: str) -> bool:
	"""Whether the app secret of any active connection signed this body. Each
	change is then checked against its own connection (_signed_by_meta)."""
	if not signature.startswith("sha256="):
		return False
	names = frappe.get_all("Channel Provider Connection", pluck="name", filters={
		"channel": "WhatsApp", "provider": "Meta Business", "active": 1})
	for name in names:
		secret = frappe.get_doc("Channel Provider Connection", name) \
			.get_password("app_secret", raise_exception=False)
		if secret and hmac.compare_digest(signature.encode(), b"sha256=" + hmac.new(
				secret.encode(), raw, hashlib.sha256).hexdigest().encode()):
			return True
	# a wrong app secret shows here: one Error Log an hour, as anyone can call
	if names and not frappe.cache.get_value("kamra_whatsapp_signature_rejected"):
		frappe.cache.set_value("kamra_whatsapp_signature_rejected", 1, expires_in_sec=3600)
		frappe.log_error(title="WhatsApp webhook signature rejected",
		                 message=f"connections={', '.join(names)}")
	return False


def _signed_by_meta(value: dict, raw: bytes, signature: str, waba_id: str | None = None) -> bool:
	"""Meta signs the raw body with the app secret (X-Hub-Signature-256:
	sha256=<hex>). Checked against the connection the message is addressed
	to; a connection without an app secret accepts nothing."""
	conn_name = _connection_for(value, waba_id)
	if not conn_name:
		return False
	secret = frappe.get_doc("Channel Provider Connection", conn_name) \
		.get_password("app_secret", raise_exception=False)
	expected = "sha256=" + hmac.new((secret or "").encode(), raw,
	                                hashlib.sha256).hexdigest()
	if not secret or not hmac.compare_digest(signature, expected):
		frappe.log_error(title="WhatsApp webhook signature rejected",
		                 message=f"connection={conn_name}")
		return False
	return True


def _caller(number: str, property: str) -> tuple[str | None, str | None]:
	"""The guest and reservation of a number; none for a BSUID. Meta sends
	E.164 without the plus."""
	from kamra.agents_channels import _resolve_caller

	if not number or is_bsuid(number):
		return None, None
	return _resolve_caller(f"+{number.lstrip('+')}", property)


def _handle_inbound(value: dict) -> None:
	"""One webhook 'value' block: store the messages, tell the assistant and
	the desk of each one."""
	phone_id = ((value.get("metadata") or {}).get("phone_number_id") or "")
	if not phone_id:
		return
	conn_name = frappe.db.get_value(
		"Channel Provider Connection",
		{"external_account_id": phone_id, "channel": "WhatsApp",
		 "provider": "Meta Business", "active": 1})
	if not conn_name:
		return
	conn = frappe.get_doc("Channel Provider Connection", conn_name)
	for status in value.get("statuses") or []:
		_refused_later(conn.property, status)

	images = []
	for msg in value.get("messages") or []:
		# a guest with a WhatsApp username comes as a BSUID, without the number
		from_number = msg.get("from") or msg.get("from_user_id") or ""
		if _seen(conn.property, msg.get("id")):
			continue  # Meta retrying its webhook: the row is there already
		event = _change(conn.property, msg)
		text = event.content if event else _body(msg)
		guest, reservation = _caller(from_number, conn.property)
		if event:
			at = _at(msg.get("timestamp"))
			waits = event.meta == "edit" and whatsapp_changes.says_something_new(conn.property, from_number, event, at)
			name = _log(conn.property, conn, "Inbound", conn.phone_number, from_number, event.type, text, guest=guest,
			            reservation=reservation, status="Received", meta_message_id=msg.get("id"),
			            refers_to=event.refers_to, at=at, answered=0 if waits else 1)
			if event.meta == "revoke" and event.refers_to:
				whatsapp_changes.settle_deleted(conn.property, from_number, event.refers_to)
			if waits:  # as a message with the new text
				_guest_said(conn, from_number, reservation, {**msg, "type": event.kind}, name, text)
			continue
		gone = whatsapp_changes.is_deleted(conn.property, from_number, "Inbound", msg.get("id"))
		kind = str(msg.get("type") or "").lower()
		media = (msg.get(kind) or {}) if kind in MEDIA_TYPES else {}
		media = media if isinstance(media, dict) else {}
		name = _log(conn.property, conn, "Inbound", conn.phone_number, from_number,
		            _wa_type(msg.get("type")), text, guest=guest, reservation=reservation,
		            status="Received", meta_message_id=msg.get("id"),
		            media_id=media.get("id"), media_mime=media.get("mime_type"), answered=1 if gone else 0)
		if gone:
			continue  # its deletion came first
		if _is_image(kind) and media.get("id"):
			images.append(name)
		_guest_said(conn, from_number, reservation, msg, name, text)
	_keep_later(images)


def _guest_said(conn, from_number: str, reservation: str | None, msg: dict, name: str, text: str) -> None:
	"""A guest's message, kept as `name`, that waits for the hotel: the assistant and the desk hear of it."""
	if _consent_keyword(conn, from_number, text):
		frappe.db.set_value("WhatsApp Message", name, "answered", 1, update_modified=False)
		return  # an opt-out or opt-in, not a service request
	# the connected assistant hears of it (kamra.assistant_conversations); while it
	# takes WhatsApp here it opens the desk's request itself (create_request)
	from kamra.assistant_conversations import ring_guest_message, whatsapp_guest_message
	taken, ring = whatsapp_guest_message(conn.property, from_number, reservation, msg)
	if ring and (taken or not (reservation and text)):  # the request below rings by itself
		ring_guest_message(conn.property, "whatsapp", from_number, "WhatsApp", reservation)
	if taken:
		return
	if reservation and text:
		# in-house guest wrote in - put it on the desk's queue
		with kept_language():
			said = _in_words(msg, text)
		frappe.get_doc({
			"doctype": "Service Ticket",
			"property": conn.property,
			"subject": f"WhatsApp: {said[:80]}",
			"description": f"From {from_number} "
			               f"(reservation {reservation}):\n\n{said}",
			"category": "Front Desk",
			"priority": "Medium",
			"reservation": reservation,
			"source": "WhatsApp",
		}).insert(ignore_permissions=True)


def _change(property: str, msg: dict, tell: bool = True) -> frappe._dict | None:
	"""What the message says of an earlier one (whatsapp_changes.read), as it is kept. One that does not say of which,
	or an edit without its text, leaves in the Error Log what it came with: the names of its fields, nothing else."""
	event = whatsapp_changes.read(msg)
	if event:
		event.content = without_checkin_link(event.content)[:MAX_CONTENT]
		if event.missing and tell:
			frappe.log_error(title=f"WhatsApp {event.meta} without all it should say ({property})", message=event.missing)
	return event


def _refused_later(property: str, status: dict) -> None:
	"""Meta took a message of the hotel's and then could not deliver it: the message says so, and why. What else Meta
	tells of a message (sent, delivered, read) changes nothing here."""
	if not isinstance(status, dict) or status.get("status") != "failed" or not status.get("id"):
		return
	name, kind = frappe.db.get_value("WhatsApp Message", {
		"property": property, "direction": "Outbound", "meta_message_id": status["id"]},
		["name", "message_type"]) or (None, None)
	if not name:
		return
	error = next((e for e in status.get("errors") or [] if isinstance(e, dict)), {})
	with kept_language():
		phrase = _meta_detail(400, json.dumps({"error": {"code": error.get("code")}}))
		if kind == "Reaction" and str(error.get("code")) == str(NOT_FOR_A_REACTION):
			phrase = _(REACTION_REFUSED)
	frappe.db.set_value("WhatsApp Message", name, {"status": "Failed", "error": phrase}, update_modified=False)


def _handle_echoes(value: dict) -> None:
	"""What the hotel sent from the WhatsApp Business app on the phone
	(coexistence): into the thread, and the assistant steps back 24 hours from
	then - a person is on it. An echo Kamra already has (its own send, Meta
	retrying) changes nothing; the app's automatic greeting, seconds after the
	guest's message, answers nobody (HR-453)."""
	from kamra.assistant_conversations import staff_replied

	conn_name = _connection_for(value)
	if not conn_name:
		return
	conn = frappe.get_doc("Channel Provider Connection", conn_name)
	images = []
	for e in value.get("message_echoes") or []:
		to = e.get("to") or e.get("to_user_id")
		if not (to and e.get("id")) or _seen(conn.property, e["id"]):
			continue
		guest, reservation = _caller(to, conn.property)
		at = _at(e.get("timestamp"))
		event = _change(conn.property, e)
		if event:
			# reacting answers the guest's last message, and nobody took the conversation over: no pause
			_log(conn.property, conn, "Outbound", to, conn.phone_number, event.type, event.content, guest=guest,
			     reservation=reservation, status="Sent", meta_message_id=e["id"], refers_to=event.refers_to, at=at)
			if event.type == "Reaction" and event.content:
				whatsapp_changes.attend(conn.property, to, event.refers_to)
			continue
		image = _image_in(e)
		name = _log(conn.property, conn, "Outbound", to, conn.phone_number, _wa_type(e.get("type")),
		            _body(e), guest=guest, reservation=reservation, status="Sent",
		            meta_message_id=e["id"], at=at, media_id=image.get("id"), media_mime=image.get("mime_type"))
		if image:
			images.append(name)
		if _automatic(conn.property, to, at):
			continue
		staff_replied(conn.property, "whatsapp", to, source="external", at=at,
		              text=_body(e) if _wa_type(e.get("type")) == "Text" else "")
	_keep_later(images)


def _image_in(msg: dict) -> dict:
	"""Meta's photo of a message ({"id", "mime_type", ...}), or {}."""
	image = msg.get(str(msg.get("type") or "").lower()) if _is_image(msg.get("type")) else None
	return image if isinstance(image, dict) and image.get("id") else {}


def _automatic(property: str, number: str, at) -> bool:
	"""A hotel message that came with the guest's, with nothing earlier waiting
	for an answer: nobody reads and answers that fast."""
	from frappe.utils import get_datetime

	from kamra.assistant_conversations import _forms
	from kamra.channel_messages import ANSWER_GAP
	waiting = [get_datetime(c) for c in frappe.get_all("WhatsApp Message", pluck="creation", filters={
		"property": property, "direction": "Inbound", "answered": 0,
		"from_number": ("in", _forms(number) or [number])})]
	at = get_datetime(at)
	return any(abs(c - at) < ANSWER_GAP for c in waiting) and not any(c <= at - ANSWER_GAP for c in waiting)


HISTORY_COMMIT_EVERY = 200
PLACEHOLDER = "media_placeholder"


def import_history(value: dict) -> int:
	"""Background job: the chats of the last six months the hotel agreed to
	share when it connected the WhatsApp Business app. Each message keeps its
	own time (so it opens no 24-hour window and the thread stays in order);
	nothing is told to the assistant, no ticket, no pause, nothing waiting for
	an answer (they were answered on the phone, or not). Only what the
	property's message retention keeps comes in. A photo of the last two weeks
	comes twice, in any order: as a "media_placeholder" among the chats, and by
	itself, in a notice with no chats. Returns the rows created."""
	from frappe.utils import add_days, cint, get_datetime, now_datetime

	log = frappe.logger("kamra.whatsapp")
	conn_name = _connection_for(value)
	if not conn_name:
		return 0
	conn = frappe.get_doc("Channel Provider Connection", conn_name)
	days = cint(frappe.db.get_value("Property", conn.property, "message_retention_days"))
	cutoff = add_days(now_datetime(), -days) if days > 0 else None
	own = "".join(ch for ch in str((value.get("metadata") or {}).get("display_phone_number")
	                               or conn.phone_number or "") if ch.isdigit())
	created, images = 0, []

	def keep(m: dict, number: str, guest: str | None, outbound: bool | None = None) -> None:
		nonlocal created
		image = _image_in(m)
		if image and _fill_placeholder(conn.property, m, image):
			images.append(m["id"])
			return
		if not m.get("id") or _seen(conn.property, m["id"]):
			return
		at = _at(m.get("timestamp"))
		if cutoff and get_datetime(at) < cutoff:
			return
		sender = str(m.get("from") or "")
		if outbound is not None:
			pass
		elif "to" in m or "to_user_id" in m:
			outbound = True
		elif m.get("from_user_id"):
			outbound = False  # only a guest has a user id
		else:  # neither: the hotel's if it came from the hotel's number
			outbound = not sender or "".join(ch for ch in sender if ch.isdigit()) == own
		event = _change(conn.property, m, tell=False)
		if event and event.missing:
			log.warning(f"WhatsApp {event.meta} without all it should say: {event.missing}")
		what = {"guest": guest, "meta_message_id": m["id"], "at": at, "refers_to": event.refers_to if event else None,
		        "media_id": image.get("id"), "media_mime": image.get("mime_type")}
		kind, text = (event.type, event.content) if event else (_wa_type(m.get("type")), _body(m))
		if outbound:
			to = m.get("to") or m.get("to_user_id") or number
			if not to:
				return  # to nobody Kamra can tell
			name = _log(conn.property, conn, "Outbound", to, conn.phone_number, kind, text,
			            status="Sent", **what)
		else:
			from_number = sender or m.get("from_user_id") or number
			name = _log(conn.property, conn, "Inbound", conn.phone_number, from_number,
			            kind, text, status="Received", answered=1, **what)
		if image:
			frappe.db.set_value("WhatsApp Message", name, "modified", now_datetime(), update_modified=False)
			images.append(m["id"])
		created += 1
		if created % HISTORY_COMMIT_EVERY == 0:
			frappe.db.commit()  # nosemgrep: frappe-manual-commit -- background job: thousands of rows in batches

	for errors in [value.get("errors")] + [h.get("errors") for h in value.get("history") or []]:
		if errors:  # e.g. 2593109: the business did not share its history
			log.warning(f"WhatsApp history not shared for {conn.name}: {json.dumps(errors)[:500]}")
	for chunk in value.get("history") or []:
		for t in chunk.get("threads") or []:
			number = t.get("id") or (t.get("context") or {}).get("user_id") or ""
			guest = _caller(number, conn.property)[0]
			for m in t.get("messages") or []:
				keep(m, number, guest)
	for field, outbound in (("messages", None), ("message_echoes", True)):
		for m in value.get(field) or []:
			if _image_in(m):
				ends = ("to", "to_user_id") if outbound else ("from", "from_user_id")
				number = next((str(m[k]) for k in ends if m.get(k)), "")
				if "".join(ch for ch in number if ch.isdigit()) == own:
					number = ""  # the hotel's own: the guest's is with the placeholder
				keep(m, number, _caller(number, conn.property)[0], outbound)
	frappe.db.commit()  # nosemgrep: frappe-manual-commit -- background job: the last batch
	keep_images(frappe.get_all("WhatsApp Message", pluck="name", filters={
		"property": conn.property, "meta_message_id": ("in", images)}) if images else [])
	return created


def _fill_placeholder(property: str, m: dict, image: dict) -> bool:
	"""The photo of the message the history brought as a placeholder. Only while it is one: not what was erased since."""
	name = frappe.db.get_value("WhatsApp Message", {
		"property": property, "meta_message_id": m.get("id"), "content": PLACEHOLDER}) if m.get("id") else None
	if name:
		frappe.db.set_value("WhatsApp Message", name, {
			"message_type": "Image", "content": without_checkin_link(_body(m))[:MAX_CONTENT],
			"media_id": image["id"], "media_mime": image.get("mime_type")})
	return bool(name)


DISCONNECT_EVENTS = {"PARTNER_REMOVED", "ACCOUNT_OFFBOARDED", "ACCOUNT_DISCONNECTED"}


def _account_update(waba_id: str | None, value: dict) -> None:
	"""The number left Kamra (the phone ~14 days unopened, the app
	disconnected): an Error Log and the desk's bell, or the assistant would go
	quiet without anyone knowing. The connection stays as it is."""
	info = value.get("disconnection_info")
	event = str(value.get("event") or "")
	if not (info or event in DISCONNECT_EVENTS):
		return
	reason = (info.get("reason") if isinstance(info, dict) else info) or event
	reason = str(reason or "")[:140]
	conn_name = _connection_for(value, waba_id)
	frappe.log_error(title="WhatsApp disconnected",
	                 message=f"event={event} reason={reason} waba={waba_id} connection={conn_name}")
	if not conn_name:
		return
	from kamra import notifications
	property = frappe.db.get_value("Channel Provider Connection", conn_name, "property")
	notifications.record(property, "front-desk",
	                     _("WhatsApp disconnected from Kamra: {0}", lang=kept_lang()).format(reason),
	                     doctype="Channel Provider Connection", name=conn_name)


# ---------------------------------------------------------------------------
# Desk conversations (the CRM-style chat view)
# ---------------------------------------------------------------------------


@frappe.whitelist()
@require_perm("WhatsApp Message", "reply_messages")
def threads(property: str):
	"""One row per guest number (the THREADS latest conversations, and every one
	that waits, however old): who, the last message, when, and whether the guest
	waits for an answer: those first. The desk's inbox - modeled on Frappe
	CRM's WhatsApp tab, but per hotel."""
	last = frappe.db.sql(  # nosemgrep: frappe-sql-format-injection -- values are parameterized; the interpolated text is a module constant
		f"""
		SELECT SUBSTRING(MAX(CONCAT(creation, name)), 27) AS name, MAX({_WAITS}) AS waits,
			MAX(creation) AS at, {_NUMBER} AS number
		FROM `tabWhatsApp Message` AS m WHERE property = %s AND {_LISTED}
		GROUP BY number HAVING number <> '' ORDER BY at DESC, name DESC""", property)
	waits = {name: bool(w) for i, (name, w, *_rest) in enumerate(last) if w or i < THREADS}
	rows = frappe.get_all("WhatsApp Message", filters={"name": ("in", list(waits))}, fields=[
		*whatsapp_changes.FIELDS, "to_number", "from_number", "guest",
		"reservation"], order_by="creation desc, name desc") if waits else []
	said = _what_they_say(property, rows)
	guests = {r.guest for r in rows if r.guest}
	names = dict(frappe.get_all("Guest", filters={"name": ("in", list(guests))},
	                            fields=["name", "full_name"], as_list=True)) if guests else {}
	out = []
	for r in rows:
		number = r.from_number if r.direction == "Inbound" else r.to_number
		out.append({
			"number": number,
			"guest": r.guest,
			"guest_name": names.get(r.guest) or number,
			"reservation": r.reservation,
			**said[r.name],
			"last_direction": r.direction,
			"last_status": r.status,
			"last_at": str(r.creation),
			"unanswered": waits[r.name],
		})
	out.sort(key=lambda t: not t["unanswered"])  # stable: the latest first within each group
	return out


def _what_they_say(property: str, rows: list) -> dict:
	"""{name: last_message, last_type, last_deleted and, for a reaction, last_target} of the last row of each
	conversation, as it reads now: the message an edit or a reaction is about, with its current text."""
	refs = list({ref for r in rows for ref in (r.meta_message_id, r.refers_to) if ref})
	chats: dict = {}
	if refs:
		about = {r.name: r for field in ("meta_message_id", "refers_to") for r in frappe.get_all(
			"WhatsApp Message", filters={"property": property, field: ("in", refs)},
			fields=[*whatsapp_changes.FIELDS, "to_number", "from_number"])}
		for r in about.values():
			chats.setdefault(_guest_of(r), []).append(r)
	now = {(number, m.meta_message_id): m for number, chat in chats.items()
	       for m in whatsapp_changes.fold(chat) if m.message_type not in whatsapp_changes.EVENTS}
	out = {}
	for r in rows:
		about = now.get((_guest_of(r), r.refers_to or r.meta_message_id))
		shown = about if about and r.message_type != "Reaction" else r
		out[r.name] = {"last_message": shown.content, "last_type": shown.message_type,
		               "last_deleted": bool(shown.get("deleted"))}
		if r.message_type == "Reaction":
			out[r.name]["last_target"] = {"type": about.message_type, "content": about.content} if about else None
	return out


def _guest_of(row) -> str:
	"""The guest's number of a message, without the plus: _NUMBER."""
	return str((row.from_number if row.direction == "Inbound" else row.to_number) or "").lstrip("+")


@frappe.whitelist(methods=["POST"])
@require_perm("WhatsApp Message", "reply_messages")
def no_reply_needed(property: str, number: str):
	"""What the guest wrote needs no answer (a "thanks"): the conversation
	leaves the unanswered ones until they write again."""
	from frappe.utils import now_datetime
	settle(property, number, now_datetime())
	return {"ok": True}


# what stays on the server of a message: where its media is, and Meta's ids
_KEPT_HERE = ("media_id", "media_file", "modified", "meta_message_id", "refers_to")


@frappe.whitelist()
@require_perm("WhatsApp Message", "reply_messages")
def thread(property: str, number: str):
	"""The conversation with one number (its latest THREAD_MESSAGES), oldest
	first, plus whether the 24-hour session window is open (a guest message in
	the last day)."""
	from kamra.assistant_conversations import _forms
	forms = _forms(number) or [number]
	rows = frappe.get_all(
		"WhatsApp Message",
		filters={"property": property},
		or_filters=[["to_number", "in", forms], ["from_number", "in", forms]],
		fields=[*whatsapp_changes.FIELDS, "template_name", "guest",
		        "reservation", "media_id", "media_mime", "media_file", "modified", "transcript"],
		order_by="creation desc, name desc", limit=THREAD_MESSAGES)
	from frappe.utils import add_to_date, get_datetime, now_datetime
	last_in = [r.creation for r in rows if r.direction == "Inbound" and r.message_type not in whatsapp_changes.EVENTS]
	session_open = bool(last_in) and get_datetime(max(last_in)) > \
		add_to_date(now_datetime(), hours=-24)
	# where the media is stays on the server: the desk gets whether it can still be played or seen
	return {
		"messages": [{**{k: v for k, v in r.items() if k not in _KEPT_HERE},
		              "creation": str(r.creation), "edited_at": str(r.edited_at) if r.edited_at else None,
		              "reactable": whatsapp_changes.takes_reaction(r),
		              "media": not r.deleted and (
			              _image_viewable(r) if r.message_type == "Image" else media_live(r.media_id, r.creation))}
		             for r in whatsapp_changes.fold(rows)],
		"session_open": session_open,
	}


@frappe.whitelist(methods=["GET"])
@require_perm("WhatsApp Message", "reply_messages")
def media_file(property: str, message: str):
	"""A guest's voice note, fetched from Meta now and played inline in the
	desk, or a photo of the conversation, the guest's or the hotel's, from its
	copy; 410 once Meta no longer keeps it (7 days) and there is no copy."""
	row = frappe.db.get_value("WhatsApp Message", str(message or ""),
	                          ["name", "property", "direction", "message_type", "media_id", "creation",
	                           "meta_message_id", "from_number", "to_number"], as_dict=True)
	if row and whatsapp_changes.is_deleted(row.property, _guest_of(row), row.direction, row.meta_message_id):
		row = None
	if row and row.property == property and row.message_type == "Image":
		return _serve_image(row.name)
	if not row or row.property != property or row.direction != "Inbound" \
			or row.message_type != "Audio" or not row.media_id:
		frappe.throw(_("Audio not found."), frappe.DoesNotExistError)
	_serve_media(row)


@frappe.whitelist(methods=["POST"])
@require_perm("WhatsApp Message", "reply_messages")
@retry_lost_race
def reply(property: str, number: str, text: str):
	"""Desk reply: free text inside the guest's 24-hour window; past it, the
	connection's follow-up template (tpl_followup: guest name, the reply)
	when it has one."""
	if not (text or "").strip():
		frappe.throw(_("Nothing to send."))
	guest = _caller(number, property)[0]
	conn = _conn(property)
	if conn and conn.get("tpl_followup") and not _window_open(property, number):
		body = " ".join(text.split())  # Meta refuses line breaks in a template parameter
		if len(body) > FOLLOWUP_MAX:
			frappe.throw(_("Too long for the follow-up template (max 900 characters)."))
		name = frappe.db.get_value("Guest", guest, "first_name") if guest else ""
		# Meta takes no empty parameter
		out = send_template(property, number, conn.tpl_followup, [name or "-", body], guest=guest)
		via = "template"
	else:
		out = send_text(property, number, text.strip(), guest=guest)
		via = "text"
	if not out.get("sent"):
		# the detail is Meta's refusal in words (131047 is the 24-hour window)
		frappe.throw(_("WhatsApp did not accept the message: {0}").format(
			out.get("detail") or out.get("reason")))
	from kamra.assistant_conversations import staff_replied
	# the assistant steps back 24 h
	staff_replied(property, "whatsapp", number, source="kamra", text=text.strip())
	return {**out, "via": via}


@frappe.whitelist(methods=["POST"])
@require_perm("WhatsApp Message", "reply_messages")
@retry_lost_race
def react(property: str, number: str, message: str, emoji: str = ""):
	"""The hotel's reaction to a message of the conversation (its `name`), in the place of the one it had; without an
	emoji, it is taken away. Only where Meta takes it: inside the guest's 24-hour window, and not past 30 days. It
	answers the guest's last message, and does not pause the assistant."""
	from kamra.assistant_conversations import _forms
	emoji = str(emoji or "").strip()
	if emoji and not whatsapp_changes.is_emoji(emoji):
		frappe.throw(_("Choose one emoji."))
	conn = _conn(property)
	if not conn:
		frappe.throw(_("WhatsApp is not connected"))
	row = frappe.db.get_value("WhatsApp Message", str(message or ""), [
		"property", "direction", "message_type", "status", "creation", "meta_message_id", "from_number", "to_number",
		"guest", "reservation"], as_dict=True)
	if not row or row.property != property or _guest_of(row) not in [f.lstrip("+") for f in _forms(number) or [number]]:
		frappe.throw(_("Message not found."), frappe.DoesNotExistError)
	if not whatsapp_changes.takes_reaction(row) or whatsapp_changes.is_deleted(
			property, number, row.direction, row.meta_message_id):
		frappe.throw(_(REACTION_REFUSED))
	if not _window_open(property, number):
		frappe.throw(_(META_ERRORS[131047]))
	payload = {"messaging_product": "whatsapp", "recipient_type": "individual", **_recipient(number),
	           "type": "reaction", "reaction": {"message_id": row.meta_message_id, "emoji": emoji}}
	ok, detail = once(("whatsapp reaction", property, number, message), lambda: _post_graph(conn, payload))
	if not ok:
		frappe.throw(detail)  # nothing is kept: the conversation stays as it was
	_log(property, conn, "Outbound", number, conn.phone_number, "Reaction", emoji, guest=row.guest,
	     reservation=row.reservation, status="Sent", meta_message_id=detail or None, refers_to=row.meta_message_id)
	if emoji:
		whatsapp_changes.attend(property, number, row.meta_message_id)
	return {"sent": True}


MAX_CAPTION = 1024  # Meta's


@frappe.whitelist(methods=["POST"])
@require_perm("WhatsApp Message", "reply_messages")
@chat_images.sends_once("whatsapp", conversation="number")
@retry_lost_race
def reply_image(property: str, number: str, data: str, client_id: str, caption: str = ""):
	"""Desk reply with an image (a data URL) and its caption, inside the guest's 24-hour window. {"sent": True, "id"},
	or {"sent": False} with "busy" (the first request with this client_id is still at it) or "unsure" (it may have gone
	out). What was refused raises, as in `reply`."""
	caption = (caption or "").strip()
	if len(caption) > MAX_CAPTION:
		frappe.throw(_("The text of an image can have 1,024 characters at most."))
	conn = _conn(property)
	if not conn:
		frappe.throw(_("WhatsApp is not connected"))
	if not _window_open(property, number):
		frappe.throw(_(META_ERRORS[131047]))
	image = chat_images.clean(chat_images.from_data_url(data))

	def upload() -> str:
		answer = _ask_graph(conn, "media", timeout=20, data={"messaging_product": "whatsapp", "type": "image/jpeg"},
		                    files={"file": ("image.jpg", image, "image/jpeg")})
		if not answer.get("id"):
			raise GraphError(400, _("WhatsApp could not process the file."))
		return answer["id"]

	def post(media_id: str) -> str:
		return _message_id(_ask_graph(conn, "messages", timeout=20, json={
			"messaging_product": "whatsapp", **_recipient(number), "type": "image",
			"image": {"id": media_id, **({"caption": caption} if caption else {})}}))

	sent, answer = once(("whatsapp image", property, number, client_id),
	                    lambda: chat_images.deliver(upload, post, GraphError))
	if not sent:
		if answer is None:
			return {"sent": False, "unsure": True}
		frappe.throw(_("WhatsApp did not accept the message: {0}").format(answer.phrase))
	name = _log(property, conn, "Outbound", number, conn.phone_number, "Image", caption or "image",
	            guest=_caller(number, property)[0], status="Sent", meta_message_id=answer or None,
	            media_mime="image/jpeg")
	frappe.db.savepoint("wa_image")
	try:
		_keep_image(name, image)
	except frappe.QueryDeadlockError:
		raise  # the message is gone with it: another go writes both
	except Exception:
		frappe.db.rollback(save_point="wa_image")  # it went out: the conversation says so, without the photo
		_log_not_kept(name)
	from kamra.assistant_conversations import staff_replied
	staff_replied(property, "whatsapp", number, source="kamra", text="")  # the assistant steps back 24 h
	return {"sent": True, "id": name}


FOLLOWUP_MAX = 900  # of the template body's 1,024, with the hotel's own words around it


def _window_open(property: str, number: str) -> bool:
	"""The guest wrote in the last 24 hours: free text reaches them."""
	from frappe.utils import add_to_date, now_datetime

	from kamra.assistant_conversations import _forms
	forms = _forms(number) or [number]
	return bool(frappe.db.exists("WhatsApp Message", {
		"property": property, "direction": "Inbound", "from_number": ("in", forms),
		"message_type": ("not in", whatsapp_changes.EVENTS),  # Meta does not say a reaction opens it
		"creation": (">", add_to_date(now_datetime(), hours=-24))}))



