"""What a guest's profile knows about their identity documents.

One place answers "is there already an ID or address proof for this guest,
is it still valid, and has it been used before?", so the guest profile and
the check-in step say the same thing.

Three rules shape it:

1. It reads; it never blocks. A missing or expired ID is a warning for the
   desk (see the `warnings` note in api.reservation_detail): the guest is at
   the counter with the card in hand and no arrival is refused over paper.
2. The scan belongs to a stay, not to the profile (kamra.id_documents), so a
   scan is reported here only when a past stay still holds one. Under the
   property's "Verify & Discard" retention nothing is held after checkout,
   and the profile keeps only the type, the last four digits, the dates and
   the fact that the ID was verified.
3. Numbers are returned as stored. Verify & Discard has already masked them
   to the last four digits at checkout (api._scrub_stay_ids).
"""

from __future__ import annotations

import base64
import mimetypes
from datetime import timedelta

import frappe
from frappe import _
from frappe.utils import add_days, get_datetime, getdate, now_datetime, nowdate

from kamra.authz import require_perm
from kamra.localization import document_country_field, guest_residence, pack_for
from kamra.panel_language import kept_lang

# a document that ends within this many days is flagged as "expiring"
EXPIRING_DAYS = 30


def id_status(expiry, has_id: bool) -> str:
	"""none (no ID recorded), valid, expiring (ends within EXPIRING_DAYS) or
	expired. A document with no expiry date is valid: many ID types never
	expire (an Aadhaar card), and an empty date is not a lapsed one."""
	if not has_id:
		return "none"
	if not expiry:
		return "valid"
	today = getdate(nowdate())
	end = getdate(expiry)
	if end < today:
		return "expired"
	if end <= getdate(add_days(today, EXPIRING_DAYS)):
		return "expiring"
	return "valid"


def used_stays_count(guest: str) -> int:
	"""How many of this guest's stays captured an ID (scan held or since
	discarded). Check-in shows it: an ID verified on earlier stays is one the
	desk can recognise rather than collect again."""
	return frappe.db.count("Reservation", {"guest": guest, "id_document": ["is", "set"]}) \
		+ frappe.db.count("Reservation", {"guest": guest, "id_document": ["is", "not set"],
		                                  "id_document_discarded": 1})


def guest_documents(guest: str, scope=None) -> dict:
	"""The guest's ID and address proof as the profile shows them.

	`scope` is the restricted user's property filter (api._property_scope),
	so a person limited to one property counts only the stays there."""
	g = frappe.get_doc("Guest", guest)
	filters: dict = {"guest": guest}
	if scope:
		filters["property"] = scope
	stays = frappe.get_all(
		"Reservation", filters=filters,
		fields=["name", "property", "status", "check_in_date",
		        "id_document", "id_document_on", "id_document_discarded"],
		order_by="check_in_date desc")
	# a stay "used" the ID when it was captured there, whether or not the
	# scan is still held
	used = [r for r in stays if r.id_document or r.id_document_discarded]
	held = [r for r in used if r.id_document]
	last_used = max((r.id_document_on for r in used if r.id_document_on), default=None)
	if not last_used and used:
		last_used = used[0].check_in_date

	has_id = bool(g.get("id_number") or g.get("id_file") or held)
	retention = _retention(guest, stays)
	country_field = document_country_field(pack_for(_only_property(stays)))

	return {
		"id": {
			"type": g.get("id_type"),
			"number": g.get("id_number"),
			# the country that issued it, where the tax or the invoice goes by it
			"country": g.get(country_field) if country_field else None,
			"country_field": country_field,
			"place_of_issue": g.get("id_place_of_issue"),
			"issue_date": str(g.get("id_issue_date") or "") or None,
			"expiry_date": str(g.get("id_expiry_date") or "") or None,
			"status": id_status(g.get("id_expiry_date"), has_id),
			"on_file": has_id,
			# the latest stay still holding a scan; the picture itself is
			# fetched through api.id_document_image, which is role gated
			"scan_reservation": held[0].name if held else None,
			"scan_on": (str(held[0].id_document_on or "") or None) if held else None,
			# an image kept on the profile itself (fetched through guest_file)
			"file": bool(g.get("id_file")),
		},
		"address_proof": {"on_file": bool(g.get("address_proof_file"))},
		"photo": bool(g.get("photo")),
		# which picture each one is, to delete that one and not the one that replaced it (remove_guest_file)
		"pictures": {"id": g.get("id_file"), "address": g.get("address_proof_file"),
		             "scan": held[0].id_document if held else None},
		"used": {
			"count": len(used),
			"last_on": str(last_used) if last_used else None,
			"last_reservation": used[0].name if used else None,
		},
		"retention": retention,
	}


# ── images kept on the profile: photo, ID, address proof ──────────────────
#
# The same pipeline as the stay's ID scan (kamra.id_documents): the browser
# sends a data URL, it is re-encoded (JPEG or PNG only, metadata stripped,
# size capped), saved as a private file, and read back through a role gated
# endpoint rather than a /private/files link. All three are optional.

GUEST_FILES = {"photo": "photo", "id": "id_file", "address": "address_proof_file",
               # a foreign guest's visa / entry document (India: visa or OCI)
               "visa": "visa_file"}


def _only_property(stays) -> str | None:
	"""The property whose rules the profile follows: the latest stay's, or the
	only one there is. A guest is of no property."""
	if stays:
		return stays[0].property
	props = frappe.get_all("Property", pluck="name", limit=2)
	return props[0] if len(props) == 1 else None


def _retention(guest: str, stays=None) -> str | None:
	"""The ID policy that governs this guest: the latest stay's property, or
	the only property on a single-property site."""
	if stays is None:
		stays = frappe.get_all("Reservation", filters={"guest": guest},
		                       fields=["property"], order_by="check_in_date desc", limit=1)
	if stays:
		return frappe.db.get_value("Property", stays[0].property, "id_retention")
	props = frappe.get_all("Property", pluck="id_retention", limit=2)
	return props[0] if len(props) == 1 else None


def _drop(guest: str, field: str) -> None:
	"""Delete the field's files, including older uploads that recorded only
	their URL and not the field."""
	from kamra.privacy import _delete_files

	_delete_files("Guest", guest, field)
	url = frappe.db.get_value("Guest", guest, field)
	if url:
		_delete_files("Guest", guest, url=url)


# what the desk writes on a profile. Not the name, the contact or the
# blacklist: those have their own functions (change of guest, set_guest_blacklist)
PROFILE_FIELDS = ("guest_notes", "vip", "nationality", "id_type", "id_number",
                  "id_place_of_issue", "id_issue_date", "id_expiry_date")


@frappe.whitelist(methods=["POST"])
@require_perm("Guest", "handle_guests", scope={"guest": "Guest"})
def save_guest_profile(guest: str, values) -> dict:
	"""Save what the desk edits on a guest's profile: `values` is
	{field: value} of PROFILE_FIELDS and, where the country's pack taxes by the
	document, of the field with the country that issued it."""
	from kamra.api import _property_scope
	values = frappe.parse_json(values) or {}
	country = guest_documents(guest, _property_scope())["id"]["country_field"]
	other = set(values) - {*PROFILE_FIELDS, country}
	if other:
		meta = frappe.get_meta("Guest")  # the field's label, as the desk reads it - not its internal name
		labels = [(df.label if (df := meta.get_field(f)) and df.label else f) for f in other]
		frappe.throw(_("This can't be changed from the guest profile: {0}.").format(
			", ".join(sorted(_(label) for label in labels))), frappe.PermissionError)
	_let_go_on_profile(guest, values)
	doc = frappe.get_doc("Guest", guest)
	doc.update(values)
	doc.save(ignore_permissions=True)
	return {"ok": True}


def _let_go_on_profile(guest: str, values: dict) -> None:
	"""Another number or type about to be written on the profile itself, for every stay it has: what the profile had of
	the document before goes, as in own_profile (its picture, unless one of today; the sex and the date of birth, with
	another number). So does the picture of each stay in house or to arrive, not one of today.
	On a shared profile nobody knows which room it is written for: who is in house keeps the one they came in with.
	The stays that are over keep the one they went by. A number taken off is another document too."""
	profile = frappe.get_doc("Guest", guest)
	given = {f: str(values[f]).strip() for f in ("id_type", "id_number") if values.get(f)}
	live = [frappe.get_doc("Reservation", r) for r in frappe.get_all(
		"Reservation", filters={"guest": guest, "status": ("in", _LIVE)}, pluck="name")]
	shared = any(_sharing(res) for res in live)
	renumbered, _retyped, corrected, other = _another_document(profile, given, shared)
	if not other and not (profile.id_number and "id_number" in values and not given.get("id_number")):
		return
	if renumbered and not corrected:
		frappe.db.set_value("Guest", guest, dict.fromkeys(("gender", "date_of_birth")))
	for res in live:
		if not (shared and res.status == "Checked In"):
			_let_go_stay_photo(res, at_desk=True)
	if not _todays_is_theirs(profile, given, shared):
		_let_go_photo(profile, None, ("Checked In", "Checked Out") if shared else ("Checked Out",))


def _field(kind: str) -> str:
	if kind not in GUEST_FILES:
		frappe.throw(_("Unknown document."))
	return GUEST_FILES[kind]


@frappe.whitelist(methods=["POST"])
@require_perm("Guest", "handle_guests", scope={"guest": "Guest"})
def save_guest_file(guest: str, kind: str, data: str) -> dict:
	"""Keep a photo, ID image or address proof on the profile, replacing the
	previous one. A property on Verify & Discard keeps no ID images, so only
	the photo is accepted there (the check-in ID step verifies and discards)."""
	from frappe.utils.file_manager import save_file

	from kamra.id_documents import _decode, _sanitise

	field = _field(kind)
	if not isinstance(guest, str) or not frappe.db.exists("Guest", guest):  # before anything is kept
		frappe.throw(_("Guest not found."))
	if kind != "photo" and _retention(guest) == "Verify & Discard":
		frappe.throw(_("This property does not keep ID images. Verify the ID at check-in instead."))
	clean = _sanitise(_decode(data))
	_drop(guest, field)
	f = save_file(fname=f"{kind}-{guest}.jpg", content=clean, dt="Guest", dn=guest,
	              df=field, is_private=1, folder="Home/Attachments")
	frappe.db.set_value("Guest", guest, field, f.file_url)
	if kind == "id":
		from kamra.localization import guest_document_changed
		guest_document_changed(guest=guest)
	return {"ok": True}


@frappe.whitelist()
@require_perm("Guest", "handle_guests", scope={"guest": "Guest"})
def guest_file(guest: str, kind: str) -> dict:
	"""One of the profile's images as a data URL."""
	field = _field(kind)
	url = frappe.db.get_value("Guest", guest, field)
	if not url:
		frappe.throw(_("Nothing on file."))
	name = frappe.db.get_value("File", {"attached_to_doctype": "Guest", "attached_to_name": guest,
	                                    "file_url": url})
	if not name:
		frappe.throw(_("That file is no longer stored."))
	doc = frappe.get_doc("File", name)
	mime = mimetypes.guess_type(doc.file_name or url)[0] or "image/jpeg"
	return {"data": f"data:{mime};base64," + base64.b64encode(doc.get_content(encodings=[])).decode(),
	        "is_image": mime.startswith("image/")}


@frappe.whitelist(methods=["POST"])
@require_perm("Guest", "handle_guests", scope={"guest": "Guest"})
def remove_guest_file(guest: str, kind: str, file: str | None = None) -> dict:
	"""Take a picture off the profile, for good. A document, only the hotel's admin (id_documents.remove_stay_document,
	with what it leaves as it was); the photo, whoever looks after the guests."""
	from kamra.id_documents import admin_only, remove_picture

	if not isinstance(guest, str):  # a filter would empty every profile it matches (Frappe checks no types in this module)
		frappe.throw(_("Guest not found."))
	field = _field(kind)
	if kind != "photo":
		admin_only()
	frappe.db.get_value("Guest", guest, "name", for_update=True)
	held = frappe.db.get_value("Guest", guest, list(GUEST_FILES.values()), as_dict=True)
	if not held or not held[field]:
		frappe.throw(_("Nothing on file."))
	if kind == "id":
		from kamra.localization import guest_document_deleted
		guest_document_deleted(guest=guest)
	remove_picture("Guest", guest, field, held[field], [(f, url) for f, url in held.items() if f != field], file)
	frappe.db.set_value("Guest", guest, field, None)
	if kind != "photo":
		said = {"id": _("ID document deleted: it cannot be recovered.", lang=kept_lang()),
		        "visa": _("Visa deleted: it cannot be recovered.", lang=kept_lang()),
		        "address": _("Address proof deleted: it cannot be recovered.", lang=kept_lang())}[kind]
		# "Info": a comment of a person's keeps a profile nobody uses (_drop_if_unused)
		frappe.get_doc("Guest", guest).add_comment("Info", said)
		from kamra.savings import log_action
		log_action("guest_document_delete", "Guest", guest, rationale=f"Guest document deleted ({kind})")
	return {"ok": True}


# ── one profile, two people ───────────────────────────────────────────────
#
# A booking of several rooms, a group or two bookings under the same name and
# phone share one profile, and the ID is kept on the profile: the document of
# one room would answer for the other, with its tax and its invoice. A document
# written from a booking therefore goes first through own_profile, which gives
# that booking the profile of the person the document is of.

# what is of the document and not of how to reach the guest: a new phone, email
# or address never gives anybody a profile of their own
DOCUMENT_FIELDS = ("id_type", "id_number", "nationality", "date_of_birth", "id_expiry_date",
                   "visa_type", "visa_number", "visa_expiry_date")
_LIVE = ("Pending Payment", "Confirmed", "Checked In")
_OVER = ("Checked Out", "Cancelled", "No Show")
# what a new profile takes from the shared one, besides the consent and the
# blacklist (which are not written on insert)
_CONTACT_FIELDS = ("first_name", "last_name", "phone", "email", "guest_category", "vip", "guest_notes")
# of the person, taken too unless the document is of another country: it may be
# the same person, whose number is being corrected
_PERSON_FIELDS = ("date_of_birth", "visa_type", "visa_number", "visa_expiry_date")
_REST_FIELDS = ("id_type", "nationality", "id_place_of_issue", "id_issue_date", "id_expiry_date", "gender",
                "address_line", "city", "residence_country")
_MARKS = ("blacklisted", "blacklist_reason", "marketing_consent", "marketing_consent_date",
          "marketing_consent_source")


def own_profile(res, typed: dict, country: str | None = None, photo: bool = False,
                at_desk: bool = False) -> str:
	"""The profile a document about to be written from booking `res` belongs on.
	The booking is moved to it when it is another one (`res.guest` too).

	`typed` is {Guest field: value} (only DOCUMENT_FIELDS count), `country` the
	country that issued the document, `photo` says a picture of it comes too, and
	`at_desk` that whoever types it has the profile's country on the screen: a
	number of the same type of document, or of a guest in house, keeps it.
	Typed by the guest, who is not asked the country, another document leaves
	it blank: the one there was is of the document it was written for, and the
	tax may go by it. The check-in asks for it.

	The picture there was is of the document it was taken of, too: another
	number or another type (not one character corrected, nor the first number of
	a profile that had none) takes it off the profile and the booking, and no
	other profile gets a copy, so the tax and the invoice do not go by somebody
	else's. The desk often scans first and types next: there one of today stays,
	on the booking or on a profile of its own. On a shared profile nobody knows
	which of the two it was taken of: from its registration card, a booking that
	shares it keeps its picture as its own (keep_shared_picture).
	It is not deleted, and the other stays of the profile that were in house
	keep it as their own (_let_go_photo). Once the stay is over nothing moves.

	- The document the profile already has: the same profile. Nobody is
	  duplicated, not even in two rooms at once.
	- Another document, or the first one: the profile that already has it, if
	  one of the same person does. If none does, and the profile is shared with
	  another stay of the same nights or group, also one that left, a new one
	  without the other person's number. A profile nobody else is in is written
	  on, as always: two stays on different dates are one guest who comes back.

	Nobody loses anything by it: the pictures of the document on the shared
	profile served both, so the other profile gets a copy where it has none (the
	guest's own replaces it), and what else it knows of the person unless the
	country is another one. The sex and the date of birth never go along with
	another number, nor out of a shared profile: it may be somebody else's
	document, and nobody would notice they are the first person's. With no
	number on the shared one nobody knows whose they are: they are asked again
	on both. For the same reason another number written on a profile nobody
	shares clears them (who booked may not be who stays), unless one character
	of it was corrected. A profile left with no stay is removed."""
	if not res.get("guest"):
		return res.get("guest")
	field = document_country_field(pack_for(res.property))
	country = _country_name(country) if field else None
	profile = frappe.get_doc("Guest", res.guest)
	given = {f: typed[f] for f in DOCUMENT_FIELDS if typed.get(f) not in (None, "")}
	if not photo and not (country and country != profile.get(field)) \
			and all(_same_text(v, profile.get(f)) for f, v in given.items()):
		return profile.name  # nothing of the document changes
	others = _sharing(res)
	known = _known_country(profile, field, [res.name, *(o.name for o in others)]) if country else None
	had = known or (profile.get(field) if field else None)
	if _same_document(profile, given, country, had):
		return profile.name
	nationality = not profile.nationality or _same_text(given.get("nationality") or profile.nationality,
	                                                    profile.nationality)
	if country and had:
		same = country == had
	elif country or not field:
		same = nationality
	else:  # no country written: the profile's stays, unless this looks like another person's document
		same = not profile.id_number or (at_desk and res.status == "Checked In") or (
			given.get("id_type") in (None, profile.id_type) and (at_desk or nationality))
	renumbered, retyped, corrected, other = _another_document(profile, given, bool(others))
	ask_country = bool(field and not country and not at_desk and (retyped or (given.get("id_number") and not corrected)))
	old_photo = other and res.status not in _OVER and not (at_desk and _todays_is_theirs(profile, given, bool(others)))
	if other and res.status not in _OVER:
		_let_go_stay_photo(res, at_desk)
	whose = ("gender", "date_of_birth")
	to = _profile_with(profile, given, country, field, res, bool(others))
	if not to:
		if not others:
			gone = (*(whose if renumbered and not corrected else ()), *((field,) if ask_country else ()))
			if gone:
				frappe.db.set_value("Guest", profile.name, dict.fromkeys(gone))
			if old_photo:
				_let_go_photo(profile, res)
			return profile.name
		to = _new_profile(profile, country or (profile.get(field) if field and same and not ask_country else None), field)
	_carry(profile, to, person=same or not profile.id_number, rest=same,
	       but=(*(whose if others or renumbered else ()), *(("id_file",) if old_photo else ())))
	if others and not profile.id_number:
		frappe.db.set_value("Guest", profile.name, dict.fromkeys(whose))
	_move_booking(res, profile, to)
	return to


def _another_document(profile, given: dict, shared: bool) -> tuple[bool, bool, bool, bool]:
	"""Whether what is written changes the number of the profile's document, or its type; whether that number is only
	one character corrected (of a profile nobody shares); and whether, all told, it is another document."""
	renumbered = bool(profile.id_number and given.get("id_number")) \
		and not _same_number(given["id_number"], profile.id_number)
	retyped = bool(given.get("id_type") and profile.id_type and given["id_type"] != profile.id_type)
	corrected = not shared and renumbered and _one_character(given["id_number"], profile.id_number)
	other = bool(profile.id_number) and not (corrected and not retyped) \
		and (renumbered or (retyped and not given.get("id_number")))
	return renumbered, retyped, corrected, other


def _todays_is_theirs(profile, given: dict, shared: bool) -> bool:
	"""Whether the profile's picture was taken today of the document now written: the desk scans first and types next.
	On a shared profile it may be the other stay's, unless what is written is that number with one character corrected."""
	photo = _photo(profile)
	if not photo or photo.owner == "Guest" or not _taken_today(photo.creation):  # the guest's came with the number they typed
		return False
	return not shared or bool(given.get("id_number") and not _another_document(profile, given, False)[3])


def keep_shared_picture(guest: str, reservation: str, image: str) -> str | None:
	"""The guest's ID from the registration card of a booking whose profile another stay shares: kept on the booking, as
	the check-in does, for it would answer for the other room too. None when nobody shares it (it goes on the profile)."""
	from kamra.id_documents import ACTIVE_STATUSES, store_id_document

	res = frappe.get_doc("Reservation", reservation)
	if res.guest != guest or res.status not in ACTIVE_STATUSES or not _sharing(res):
		return None
	return store_id_document(res, image, source="Desk")


def _same_text(a, b) -> bool:
	return str(a or "").strip().casefold() == str(b or "").strip().casefold()


def _country_name(value: str | None) -> str | None:
	"""A Country by its name or its two-letter code; None for anything else (who
	saves it refuses it)."""
	value = (value or "").strip()
	if not value:
		return None
	return frappe.db.exists("Country", value) or (
		frappe.db.get_value("Country", {"code": value.lower()}, "name") if len(value) == 2 else None)


def _sharing(res) -> list:
	"""The other stays on this booking's profile, the ones that left too, that
	cannot be the same person's next visit: a night in common, or the same group.
	The one that left keeps its person's document: its invoice may still be due."""
	def nights(r):
		first = getdate(r.check_in_date)
		return first, max(getdate(r.check_out_date), first + timedelta(days=1))  # day use is its day
	start, end = nights(res)
	out = []
	for r in frappe.get_all("Reservation", filters={"guest": res.guest, "name": ("!=", res.name),
	                                                "status": ("in", (*_LIVE, "Checked Out"))},
	                        fields=["name", "check_in_date", "check_out_date", "group_booking"]):
		first, last = nights(r)
		if (first < end and start < last) or (r.group_booking and r.group_booking == res.get("group_booking")):
			out.append(r)
	return out


def _known_country(profile, field: str | None, stays: list) -> str | None:
	"""The country of the profile's document: the one written or, without it, the
	one the pack already takes for one of its stays (a national ID, say)."""
	if not field:
		return None
	if profile.get(field):
		return profile.get(field)
	pack = pack_for(frappe.db.get_value("Reservation", stays[0], "property"))
	for stay in stays:
		country = (guest_residence(pack, stay) or {}).get("country")
		if country:
			return country
	return None


def _plain_number(v: str | None) -> str:
	return "".join(c for c in str(v or "") if c.isalnum() or c == "•").casefold()


def _one_character(new: str, old: str) -> bool:
	"""Whether `new` is `old` with one character corrected, added or dropped, or
	two neighbours swapped. Of a masked one, its last characters are compared:
	what the check-in screen sees (oneCharacter in CheckInDialog.tsx)."""
	def near(a, b):
		i = next((i for i, (x, y) in enumerate(zip(a, b, strict=False)) if x != y), min(len(a), len(b)))
		return (a[i + 1:] == b[i + 1:] or a[i + 1:] == b[i:] or a[i:] == b[i + 1:]
		        or (a[i:i + 2] == b[i:i + 2][::-1] and a[i + 2:] == b[i + 2:]))
	new, old = _plain_number(new), _plain_number(old)
	if "•" not in old:
		return near(new, old)
	old = old.lstrip("•")
	return any(near(new[-n:], old) for n in range(max(len(old) - 1, 1), len(old) + 2))


def _same_number(a: str | None, b: str | None) -> bool:
	"""Whether two ID numbers are one, however they were punctuated. One masked
	at an earlier check-out (its last digits) matches the whole number."""
	a, b = _plain_number(a), _plain_number(b)
	if not a or not b:
		return False
	if "•" in a or "•" in b:
		tail_a, tail_b = a.lstrip("•"), b.lstrip("•")
		return bool(tail_a and tail_b) and (a.endswith(tail_b) if len(tail_b) <= len(tail_a) else b.endswith(tail_a))
	return a == b


def _same_document(profile, given: dict, country: str | None, known: str | None) -> bool:
	"""Whether what is written is the document the profile has, or completes it.
	A profile with no number and no country has none yet."""
	if country and known and country != known:
		return False
	if given.get("id_number"):
		return _same_number(given["id_number"], profile.id_number)
	if not profile.id_number and not (known and country):
		return False
	return not (given.get("id_type") and profile.id_type) or given["id_type"] == profile.id_type


def _profile_with(profile, given: dict, country: str | None, field: str | None, res, shared: bool) -> str | None:
	"""Another profile of the same person (the name, with the phone, the email or
	a room of the same group) that already has this document: its number or,
	where neither has a number, its country."""
	number = given.get("id_number")
	if not number and not (country and (shared or not profile.id_number)):
		return None
	fields = ["name", "phone", "email", "id_number", *([field] if field else [])]
	group = set(frappe.get_all("Reservation", filters={"group_booking": res.group_booking}, pluck="guest")) \
		if res.get("group_booking") else set()
	phones = {p for p in (profile.phone, given.get("phone")) if p}
	for g in frappe.get_all("Guest", filters={"full_name": profile.full_name, "name": ("!=", profile.name)},
	                        fields=fields, order_by="creation asc"):
		if not (g.phone in phones or (g.email and g.email == profile.email) or g.name in group):
			continue
		theirs = g.get(field) if field else None
		if number:
			if _same_number(number, g.id_number) and not (country and theirs and country != theirs):
				return g.name
		elif not g.id_number and theirs == country:
			return g.name
	return None


def _new_profile(profile, country: str | None, field: str | None) -> str:
	new = frappe.get_doc({"doctype": "Guest", **{f: profile.get(f) for f in _CONTACT_FIELDS}})
	if field:
		new.set(field, country)
	new.insert(ignore_permissions=True)
	return new.name


def _carry(profile, to: str, person: bool, rest: bool, but: tuple = ()) -> None:
	"""What the profile `to` lacks and the shared one has (own_profile says what),
	except the fields in `but`."""
	meta = frappe.get_meta("Guest")
	fields = [f for f in ("vip", "guest_notes", *_MARKS, *(_PERSON_FIELDS if person else ()),
	                      *(_REST_FIELDS if rest else ()))
	          if f not in but and meta.has_field(f) and profile.get(f)]
	has = frappe.db.get_value("Guest", to, fields, as_dict=True) if fields else {}
	lacks = {f: profile.get(f) for f in fields if not has.get(f)}
	if lacks:
		frappe.db.set_value("Guest", to, lacks, update_modified=False)
	_copy_files(profile, to, tuple(f for f in ("id_file", "address_proof_file", *(("visa_file", "photo") if person else ()))
	                               if f not in but))


def _copy_files(profile, to: str, fields: tuple) -> None:
	for field in fields:
		file = not frappe.db.get_value("Guest", to, field) and _photo(profile, field)
		if file:
			frappe.db.set_value("Guest", to, field, _copy_file(file, "Guest", to, field), update_modified=False)


def _photo(profile, field: str = "id_file"):
	"""The File of one picture of the profile, or None."""
	return profile.get(field) and frappe.db.get_value("File", {
		"attached_to_doctype": "Guest", "attached_to_name": profile.name, "file_url": profile.get(field)},
		["name", "owner", "creation"], as_dict=True, order_by="creation desc")


def _copy_file(file, doctype: str, name: str, field: str) -> str:
	"""Another File of the same picture, taken when it was. Its address."""
	old = frappe.get_doc("File", file.name)
	copy = frappe.get_doc({  # as bytes: read as text, a very small picture would be written back broken
		"doctype": "File", "file_name": old.file_name, "attached_to_doctype": doctype, "attached_to_name": name,
		"attached_to_field": field, "is_private": 1, "content": old.get_content(encodings=[]),
	}).insert(ignore_permissions=True)
	copy.db_set("creation", file.creation, update_modified=False)
	return copy.file_url


def _taken_today(when) -> bool:
	"""Today, or a few hours ago: past midnight, the arrival is still the same."""
	return bool(when) and (getdate(when) == getdate() or get_datetime(when) > now_datetime() - timedelta(hours=6))


def _let_go_stay_photo(res, at_desk: bool) -> None:
	"""The picture handed in for this booking, when another document is written. The guest's link sends it before
	what they type: one sent since the last time they did is of this document. At the desk, one of today is too,
	unless the guest sent it with the document they typed: another person may have come."""
	taken, sent = res.get("id_document_on"), res.get("precheckin_on")
	by_guest = res.get("id_document_source") == "Guest"
	typed_after = by_guest and taken and sent and get_datetime(taken) <= get_datetime(sent)  # of what the guest typed
	if not res.get("id_document") or (_taken_today(taken) and not typed_after if at_desk else taken and (
			by_guest and not typed_after)):
		return
	gone = {"id_document": None, "id_document_source": None, "id_document_on": None}
	frappe.db.set_value("Reservation", res.name, gone, update_modified=False)
	res.update(gone)


def _let_go_photo(profile, res, keep: tuple = ("Checked In", "Checked Out")) -> None:
	"""The profile's picture of the document it had, off it. The other stays of the profile that went by it (their tax,
	their invoice) keep it as their own: it may be asked for years later. `res`: the booking the other document is
	written from, None when it is on the profile itself; `keep`: the status of those that keep it."""
	file = _photo(profile)
	for stay in file and frappe.get_all("Reservation", pluck="name", filters={
			"guest": profile.name, "name": ("!=", res.name if res else ""),
			"status": ("in", keep),
			"id_document": ("is", "not set"), "id_document_discarded": 0}) or []:
		frappe.db.set_value("Reservation", stay, {
			"id_document": _copy_file(file, "Reservation", stay, "id_document"), "id_document_on": file.creation,
			"id_document_source": "Guest" if file.owner == "Guest" else "Desk"}, update_modified=False)
	if _retention(profile.name) == "Verify & Discard":  # nothing would clear it at the check-out
		_drop(profile.name, "id_file")
	frappe.db.set_value("Guest", profile.name, "id_file", None)


def _move_booking(res, profile, to: str) -> None:
	"""The booking and its own documents to the profile `to`. Not the change of
	guest of the desk (api.change_booking_guest): it is the same booking of the
	same person, so its photo, its signature and its online check-in stay."""
	from kamra.api import _BOOKING_GUEST_DOCS
	name = frappe.db.get_value("Guest", to, "full_name")
	frappe.db.set_value("Reservation", res.name, {"guest": to, "guest_name": name})
	res.guest, res.guest_name = to, name
	for doctype in _BOOKING_GUEST_DOCS:
		meta = frappe.get_meta(doctype)
		if not (meta.has_field("guest") and meta.has_field("reservation")):
			continue
		values = {"guest": to, **({"guest_name": name} if meta.has_field("guest_name") else {})}
		for row in frappe.get_all(doctype, filters={"reservation": res.name, "guest": profile.name}, pluck="name"):
			frappe.db.set_value(doctype, row, values, update_modified=False)
	res.add_comment("Comment", _("Guest changed from {0} to {1}.", lang=kept_lang()).format(
		f"{profile.full_name} ({profile.name})", f"{name} ({to})"))
	_drop_if_unused(profile, field=document_country_field(pack_for(res.property)))


def _drop_if_unused(profile, field: str | None) -> None:
	"""The profile the booking left, once no stay is on it (what it knew is on the
	other one): removed for good or, where something else still names it (a
	message, a lost item) or someone wrote a comment on it, without its document
	and pictures. No personal data stays where no check-out would ever clear it."""
	if frappe.db.exists("Reservation", {"guest": profile.name}):
		return
	# deleting it takes its timeline with it
	if not frappe.db.exists("Comment", {"reference_doctype": "Guest", "reference_name": profile.name, "comment_type": "Comment"}):
		frappe.db.savepoint("drop_guest")
		try:
			frappe.delete_doc("Guest", profile.name, ignore_permissions=True, delete_permanently=True)
			return
		except frappe.LinkExistsError:
			frappe.db.rollback(save_point="drop_guest")
			frappe.clear_last_message()
	for kept in GUEST_FILES.values():
		_drop(profile.name, kept)
	meta = frappe.get_meta("Guest")
	gone = (*DOCUMENT_FIELDS, *_REST_FIELDS, *GUEST_FILES.values(), *([field] if field else []))
	frappe.db.set_value("Guest", profile.name, {f: None for f in gone if meta.has_field(f)}, update_modified=False)
