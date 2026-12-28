"""Guest ID scans - the only place in Kamra that writes a private file.

Two callers, one gate: the guest's token-gated self check-in
(public_api.precheckin_upload_id) and the desk's authenticated counter
capture (api.upload_id_document). Both land in the same shape, so retention
only ever has to know about one shape.

Three things here are deliberate and will look wrong to someone skimming:

1. is_private=1 IS A LITERAL, never a parameter. Frappe's own upload_file
   takes is_private from the client form_dict - i.e. it trusts the browser to
   protect an Aadhaar scan. Nothing in this module can be talked into writing
   an ID where the public web can read it, because there is no argument that
   would do it.

2. THE FILE HANGS OFF THE RESERVATION, NOT THE GUEST. Guest is a shared
   profile keyed by phone, reused across stays. If the scan lived there,
   checkout of one stay would delete a document a repeat guest's OTHER live
   stay still needs. (_scrub_stay_ids already has that bug for the id_number
   TEXT - tolerable, the desk retypes it. For a file it is irreversible.)
   Attaching per-reservation makes cross-stay safety structural.

3. RE-ENCODING IS THE SECURITY BOUNDARY, not the format check. See _sanitise.

The image is deleted at checkout under the property's "Verify & Discard"
retention (see discard_id_document, called from api._scrub_stay_ids). Note
for anyone reading this before an audit: `bench backup --with-files` tars
private/files, so a scan survives in backups after that delete. No code here
fixes that; it is a backup-rotation decision. Do not let the guest-facing
copy over-promise.
"""

import base64
import io

import frappe
from frappe import _
from frappe.utils import escape_html

from kamra.authz import ADMIN, require_perm, role_names
from kamra.lost_race import retry_lost_race
from kamra.panel_language import kept_lang

# The client downscales to ~400KB before sending; this is the ceiling for a
# hostile caller, not a target. Capped BEFORE decode - a 500MB base64 string
# must not become 375MB of RAM on the way to being rejected.
MAX_BYTES = 4 * 1024 * 1024
MAX_EDGE = 2000
ALLOWED_FORMATS = {"JPEG", "PNG"}
DOC_FIELD = "id_document"
ACTIVE_STATUSES = ("Confirmed", "Checked In")


def _decode(data: str) -> bytes:
	"""data:image/jpeg;base64,... -> bytes."""
	if not data or not str(data).startswith("data:image/") or "," not in data:
		frappe.throw(_("Please upload a photo of your ID."))
	b64 = data.split(",", 1)[1]
	# 4/3 is base64's expansion; check the encoded length first so we never
	# allocate the decoded payload of something absurd.
	if len(b64) > (MAX_BYTES * 4 // 3) + 1024:
		frappe.throw(_("That photo is too large. Please retake it."))
	try:
		raw = base64.b64decode(b64, validate=True)
	except Exception:
		frappe.throw(_("That file didn't upload correctly. Please try again."))
	if not raw:
		frappe.throw(_("Please upload a photo of your ID."))
	if len(raw) > MAX_BYTES:
		frappe.throw(_("That photo is too large. Please retake it."))
	return raw


def _sanitise(raw: bytes) -> bytes:
	"""Return bytes we are certain are a plain JPEG, because we made them.

	Sniffing magic bytes only tells you the first few bytes look like an
	image; a JPEG with a webshell appended still starts with \\xff\\xd8.
	Re-encoding guarantees the OUTPUT is a JPEG this function wrote, so
	polyglots and appended payloads die on the way through rather than being
	detected. It also strips EXIF - which on a phone photo of an Aadhaar card
	carries the GPS coordinates of the guest's home.

	Never trust the filename or the Content-Type; Pillow's verdict is the
	only one that counts.
	"""
	from PIL import Image

	try:
		probe = Image.open(io.BytesIO(raw))
		probe.verify()  # structural check; leaves the object unusable
		fmt = probe.format
	except frappe.ValidationError:
		raise
	except Exception:
		frappe.throw(_("That doesn't look like a photo. Please retake it."))
		raise  # frappe.throw always raises; CodeQL does not treat it as noreturn
	if fmt not in ALLOWED_FORMATS:
		frappe.throw(_("Please upload a JPG or PNG photo."))
		raise
	try:
		img = Image.open(io.BytesIO(raw))  # reopen: verify() consumed it
		img = img.convert("RGB")  # drops alpha/palette tricks
		img.thumbnail((MAX_EDGE, MAX_EDGE))
		out = io.BytesIO()
		img.save(out, format="JPEG", quality=82)  # no exif= -> stripped
		return out.getvalue()
	except Exception:
		frappe.throw(_("That photo couldn't be processed. Please retake it."))
		raise


def _existing(reservation: str) -> list:
	"""Files already attached to this booking's ID field. Queried by the
	attachment fields rather than by parsing Reservation.id_document, so a
	file orphaned by a half-failed replace is still found and cleaned up."""
	return frappe.get_all("File", filters={
		"attached_to_doctype": "Reservation",
		"attached_to_name": reservation,
		"attached_to_field": DOC_FIELD,
	}, pluck="name")


def documents_on_file(res) -> list[dict]:
	"""The documents a stay's screens can open and whose each one is: the main
	guest's ID (the one handed in for this stay, else the profile's), visa and
	address proof, and each occupant's ID. Only what this user may open
	(api.id_document_image, guest_documents.guest_file), and never the picture:
	`file` tells one picture from the one that replaces it. A document of the
	profile carries its `guest`; an occupant's, their `row`."""
	def may(doctype: str, needs: str) -> bool:
		return bool(frappe.has_permission(doctype, needs, ignore_share_permissions=True))

	stay, profile = may("Reservation", "handle_stays"), may("Guest", "handle_guests")
	found = []  # (kind, person, occupant's row, profile, the picture's address)
	if stay and res.get("id_document"):
		found.append(("id", res.guest_name, None, None, res.id_document))
	if profile and res.guest:
		held = frappe.db.get_value("Guest", res.guest, ["id_file", "visa_file", "address_proof_file"], as_dict=True) or {}
		found += [(kind, res.guest_name, None, res.guest, held.get(field)) for kind, field in (
			("id", "id_file"), ("visa", "visa_file"), ("address", "address_proof_file"))
			if held.get(field) and not (kind == "id" and found)]
	if stay:
		found += [("id", o.full_name, o.name, None, o.id_file) for o in res.get("occupants") or [] if o.get("id_file")]
	if not found:
		return []
	files = {(f.attached_to_doctype, f.file_url): f.name for f in frappe.get_all("File", filters={
		"attached_to_doctype": ("in", ("Reservation", "Guest")), "attached_to_name": ("in", [n for n in (res.name, res.guest) if n]),
		"file_url": ("in", [url for *_rest, url in found])}, fields=["name", "attached_to_doctype", "file_url"])}
	return [{"kind": kind, "person": person, "row": row, "guest": guest, "file": file}
	        for kind, person, row, guest, url in found
	        if (file := files.get(("Guest" if guest else "Reservation", url)))]


def store_id_document(res, data: str, source: str) -> str:
	"""Replace (never append) this booking's ID scan. Returns the file_url.

	`res` is a Reservation doc. This function does NOT check who is calling -
	the caller proves that: the guest endpoint by resolving a 96-bit token,
	the desk endpoint by @require_roles.
	"""
	if res.status not in ACTIVE_STATUSES:
		frappe.throw(_("This booking is no longer active."))

	clean = _sanitise(_decode(data))

	for old in _existing(res.name):  # one scan per booking, always
		try:
			frappe.delete_doc("File", old, ignore_permissions=True,
			                  delete_permanently=True)
		except Exception:
			from kamra.privacy import guest_traceback
			frappe.log_error(title=f"ID document: stale file kept ({res.name})",
			                 message=guest_traceback(res))

	from frappe.utils.file_manager import save_file
	f = save_file(
		fname=f"id-{res.name}.jpg",
		content=clean,
		dt="Reservation",
		dn=res.name,
		df=DOC_FIELD,
		is_private=1,
		folder="Home/Attachments",
	)
	frappe.db.set_value("Reservation", res.name, {
		DOC_FIELD: f.file_url,
		"id_document_source": source,
		"id_document_on": frappe.utils.now_datetime(),
		"id_document_discarded": 0,
	}, update_modified=False)
	from kamra.localization import guest_document_changed
	guest_document_changed(reservation=res.name)
	return f.file_url


def discard_id_document(reservation: str) -> int:
	"""Verify & Discard: the scan leaves with the guest. Returns how many
	files went.

	Deliberately swallows its own errors. This runs inside checkout - a file
	Frappe cannot delete must never strand a guest at the desk with their
	luggage in the lobby. It logs and lets checkout finish; the leftover is a
	cleanup problem, not a service-stopping one.

	delete_doc, never os.unlink: File.on_trash -> delete_file_data_content
	handles the disk unlink AND the case where another File row shares the
	same content hash. Unlinking by hand would corrupt an unrelated
	attachment. delete_permanently=True because otherwise Frappe keeps a
	Deleted Document row holding the filename and trail - and "we deleted it"
	should mean it.
	"""
	gone = 0
	try:
		for name in _existing(reservation):
			frappe.delete_doc("File", name, ignore_permissions=True,
			                  delete_permanently=True)
			gone += 1
		frappe.db.set_value("Reservation", reservation, {
			DOC_FIELD: None,
			"id_document_discarded": 1,
		}, update_modified=False)
	except frappe.QueryDeadlockError:
		raise  # the whole transaction is gone, the check-out included
	except Exception:
		from kamra.privacy import guest_traceback
		frappe.log_error(title=f"ID document discard failed: {reservation}",
		                 message=guest_traceback(("Reservation", reservation)))
	return gone


# ── an admin deletes a document ───────────────────────────────────────────

def admin_only() -> None:
	"""The rule of the room swap (kamra.room_swap): the desk replaces a document, only the hotel's admin deletes it."""
	from kamra.api import _is_admin
	if not _is_admin():
		frappe.throw(_("Not permitted - needs one of: {0}.").format(role_names(ADMIN)), frappe.PermissionError)


@frappe.whitelist(methods=["POST"])
@require_perm("Reservation", "handle_stays")
@retry_lost_race
def remove_stay_document(reservation: str, row: str | None = None, file: str | None = None) -> dict:
	"""Delete for good the ID handed in for this stay or, with `row`, that occupant's: one that is not theirs. Not
	"verified and discarded": check-in asks for it again. What was typed (number, country) stays, and so does the
	price of a stay that already checked in. `file`: the one on the screen (see remove_picture)."""
	admin_only()
	frappe.db.get_value("Reservation", reservation, "name", for_update=True)
	res = frappe.get_doc("Reservation", reservation)
	pictures = [(None, DOC_FIELD, res.get(DOC_FIELD))]
	for o in res.get("occupants") or []:
		pictures += [(o.name, None, o.get("id_file")), (None, None, o.get("photo"))]
	mine = next((p for p in pictures if p[0] == row and (row or p[1])), None)
	if not (mine and mine[2]):
		frappe.throw(_("No ID document on this booking."))
	if not row:
		from kamra.localization import guest_document_deleted
		guest_document_deleted(reservation=res.name)
	remove_picture("Reservation", res.name, mine[1], mine[2], [p[1:] for p in pictures if p is not mine], file)
	if row:
		frappe.db.set_value("Stay Occupant", row, "id_file", None, update_modified=False)
	else:
		frappe.db.set_value("Reservation", res.name, {
			DOC_FIELD: None, "id_document_source": None, "id_document_on": None}, update_modified=False)
	what = _("ID document of another guest deleted: it cannot be recovered.", lang=kept_lang()) if row \
		else _("ID document deleted: it cannot be recovered.", lang=kept_lang())
	res.add_comment("Comment", what)
	from kamra.savings import log_action
	log_action("id_document_delete", "Reservation", res.name, res.property,
	           rationale="Occupant's ID document deleted" if row else "ID document deleted")
	return {"ok": True}


def remove_picture(doctype: str, name: str, field: str | None, url: str, others: list, seen: str | None = None) -> None:
	"""Delete the File of one picture of a stay or a profile. Another booking's or profile's with the same picture is
	another File over the same bytes, and Frappe keeps those while anyone has them (see discard_id_document).

	`others`: (field, address) of the other pictures of this same record: two equal ones have one address, and an
	occupant's File names no field, so one is left for each that needs it. `seen`: the File, or the address, of the
	picture the admin was looking at: another one in its place by now is not deleted."""
	if seen and seen != url and frappe.db.get_value(
			"File", seen, ["attached_to_doctype", "attached_to_name", "file_url"]) != (doctype, name, url):
		frappe.throw(_("This document was changed while you were looking at it. Check it and try again."))
	rows = [f for f in frappe.get_all("File", filters={"attached_to_doctype": doctype, "attached_to_name": name},
		fields=["name", "file_name", "file_url", "attached_to_field"], order_by="creation asc, name asc")
		if f.file_url == url or field and f.attached_to_field == field]
	named = {f.attached_to_field for f in rows if f.attached_to_field}
	gone = [f for f in rows if field and f.attached_to_field == field]
	loose = [f for f in rows if not f.attached_to_field]
	needed = sum(1 for of, address in others if address == url and of not in named)
	gone += loose[:max(0, len(loose) - needed)]
	for f in gone:
		frappe.delete_doc("File", f.name, force=True, ignore_permissions=True, delete_permanently=True)
	# Frappe writes the file's name in the record's history, when it comes and when it goes
	names = {n for f in gone if f.file_name for n in (f.file_name, escape_html(f.file_name))}
	for c in frappe.get_all("Comment", filters={"reference_doctype": doctype, "reference_name": name,
			"comment_type": ("in", ("Attachment", "Attachment Removed"))}, fields=["name", "content"]):
		if any(n in (c.content or "") for n in names):
			frappe.db.delete("Comment", {"name": c.name})
