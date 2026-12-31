"""The images of the guest conversations (WhatsApp and the platforms): what comes in or goes out is always a JPEG made
here, and one the desk sends goes out once.

Made here, not checked: whatever hides in the file (where the photo was taken, something appended to it) stays behind,
and the format is what Pillow opens, never the name or the type it came with (as in id_documents._sanitise)."""

from __future__ import annotations

import base64
import hashlib
import inspect
import io
import json
import re
import threading
import time
from functools import wraps

import frappe
from frappe import _

MAX_UPLOAD = 8 * 1024 * 1024  # what the browser may send; it makes the photo smaller before
MAX_PIXELS = 17_000_000  # the largest photo WhatsApp makes (4,096 a side); one of 40 Mpx took 600 MB to open
MAX_SCANS = 100  # a progressive JPEG has about ten; one with thousands takes minutes
_ONE_AT_A_TIME = threading.Lock()  # opening one takes up to 260 MB, and a worker answers several requests at once
MAX_BYTES = 1_000_000  # Booking.com takes no more in one go; Meta and Airbnb take more
MAX_EDGE = 2048
FORMATS = ("JPEG", "PNG", "WEBP", "GIF")
# what Pillow calls each; MPO is the JPEG of a phone that keeps more than one picture in it
_MIMES = {"JPEG": "image/jpeg", "MPO": "image/jpeg", "PNG": "image/png", "WEBP": "image/webp", "GIF": "image/gif"}

_CLIENT_ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
KEPT_FOR = 24 * 3600
STUCK_AFTER = 120  # seconds: nobody is still sending it, and it may have gone out
SAFE, UNSURE, SENT = "safe", "unsure", "sent"  # what is known of the one going out: SAFE, it did not


class NotAnImage(frappe.ValidationError):
	"""Not one of FORMATS, or damaged, or too large to open."""


def _too_large():
	frappe.throw(_("The image is too large. Choose a smaller one."), NotAnImage)


def from_data_url(data) -> bytes:
	"""data:image/...;base64,... -> bytes. Its length is looked at before it is decoded."""
	head, _comma, b64 = str(data or "").partition(",")
	if len(b64) > MAX_UPLOAD * 4 // 3 + 4:
		_too_large()
	try:
		if not re.fullmatch(r"data:image/[a-z0-9.+-]+;base64", head, re.IGNORECASE):
			raise ValueError
		raw = base64.b64decode(b64, validate=True)
		if not raw:
			raise ValueError
	except ValueError:
		frappe.throw(_("That file didn't upload correctly. Please try again."), NotAnImage)
	return raw


def mime_of(content: bytes) -> str | None:
	"""The type of an image by its content; None if it is not one of FORMATS."""
	from PIL import Image
	try:
		return _MIMES.get(Image.open(io.BytesIO(content), formats=FORMATS).format)
	except Exception:
		return None


def clean(raw: bytes) -> bytes:
	with _ONE_AT_A_TIME:
		return _clean(raw)


def _clean(raw: bytes) -> bytes:
	"""The image as a JPEG of ours: upright, on white, the first picture of several, with nothing else of the file it
	came in, of MAX_EDGE and MAX_BYTES at most."""
	from PIL import Image, ImageOps
	try:
		img = Image.open(io.BytesIO(raw), formats=FORMATS)  # only its header
		large = img.width * img.height > MAX_PIXELS or raw.count(b"\xff\xda") > MAX_SCANS and img.format in ("JPEG", "MPO")
	except Image.DecompressionBombError:
		large = True
	except Exception:
		frappe.throw(_("Choose a JPG, PNG, WebP or GIF image."), NotAnImage)
	if large:
		_too_large()
	try:
		img.draft("RGB", (MAX_EDGE, MAX_EDGE))  # a JPEG is opened no larger than it is needed
		ImageOps.exif_transpose(img, in_place=True)
		see_through = img.has_transparency_data
		img = img.convert("RGBA" if see_through else "RGB")
		img.thumbnail((MAX_EDGE, MAX_EDGE))
		if see_through:
			white = Image.new("RGB", img.size, "white")
			white.paste(img, mask=img.getchannel("A"))
			img = white
		img.info.clear()  # Pillow writes a JPEG's comment again
		for edge in (MAX_EDGE, 1600, 1200, 900, 600):
			img.thumbnail((edge, edge))
			for quality in (85, 75, 62, 50):
				out = io.BytesIO()
				img.save(out, format="JPEG", quality=quality, optimize=True)
				if out.tell() <= MAX_BYTES:
					return out.getvalue()
		raise ValueError("it does not fit")
	except Exception:
		frappe.throw(_("Choose a JPG, PNG, WebP or GIF image."), NotAnImage)


def serve(content: bytes, name: str, mime: str | None) -> None:
	"""Hand a file over as the response: an image is shown, anything else is a download. The browser takes it for what
	Kamra says it is, and nobody keeps it on the way."""
	frappe.local.response.update({
		"type": "download",
		"filename": name,
		"filecontent": content,
		"content_type": mime or "application/octet-stream",
		"display_content_as": "inline" if mime else "attachment",
	})
	headers = getattr(frappe.local, "response_headers", None)
	if headers is not None:
		headers.set("X-Content-Type-Options", "nosniff")
		headers.set("Cache-Control", "private")


# --- one image, one message --------------------------------------------------


def sends_once(channel: str, conversation: str):
	"""For the endpoint that sends an image: the browser gives each one its number (`client_id`), and the same number in
	the same conversation (the argument named `conversation`) goes out once in a day, whatever happened to the first
	answer. The endpoint sends with `deliver`.

	Outside retry_lost_race: the second go of a request is the same request, not another one with its number."""
	def decorate(fn):
		signature = inspect.signature(fn)

		@wraps(fn)
		def wrapper(*args, **kwargs):
			asked = signature.bind(*args, **kwargs).arguments
			client_id = str(asked["client_id"] or "").lower()
			if not _CLIENT_ID.fullmatch(client_id):
				frappe.throw(_("That file didn't upload correctly. Please try again."))
			where = json.dumps([asked["property"], channel, re.sub(r"\W", "", str(asked[conversation])), client_id])
			key = frappe.cache.make_key("kamra:chat_image:" + hashlib.sha256(where.encode()).hexdigest())
			if not _keep(key, "sending", only_new=True):
				return _earlier(key)
			before, out = frappe.flags.kamra_image, frappe._dict(state=SAFE, id="")
			frappe.flags.kamra_image = out
			try:
				answer = fn(*args, **kwargs)
				out.id = answer.get("id") or out.id
				return answer
			finally:  # also when it raises: what went out is not undone by what failed after it
				frappe.flags.kamra_image = before
				if out.state == SAFE:
					frappe.cache.delete(key)
				else:
					_keep(key, out.state, id=out.id)
		return wrapper
	return decorate


def _keep(key, state: str, only_new: bool = False, **more) -> bool:
	return bool(frappe.cache.set(key, json.dumps({"state": state, "at": time.time(), **more}), nx=only_new, ex=KEPT_FOR))


def _earlier(key) -> dict:
	"""What the first request with that number came to."""
	kept = frappe.cache.get(key)
	kept = json.loads(kept) if kept else {}
	if kept.get("state") == SENT:
		return {"sent": True, "id": kept["id"]}
	if kept.get("state") == UNSURE or kept and time.time() - kept["at"] > STUCK_AFTER:
		return {"sent": False, "unsure": True}
	return {"sent": False, "busy": True}  # or it was refused just now: asking again sends it


def deliver(upload, post, error: type[Exception]) -> tuple[bool, object]:
	"""For lost_race.once: (True, what `post` answers), (False, the refusal: nothing went out) or (False, None: it may
	have). `upload()` leaves the file with them and `post(file)` sends it; both raise `error`, with the HTTP `status` of
	the refusal or 0 if there was no answer. A file that did not get there is a refusal: there is no message yet."""
	out = frappe.flags.kamra_image
	try:
		file = upload()
	except error as exc:
		return False, exc
	out.state = UNSURE
	try:
		answer = post(file)
	except error as exc:
		if not 400 <= exc.status < 500:
			return False, None
		out.state = SAFE
		return False, exc
	out.state = SENT
	return True, answer
