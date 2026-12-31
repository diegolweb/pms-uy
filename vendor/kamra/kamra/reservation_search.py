"""One search of reservations by text for the whole panel: the search on top (find_reservations), the Reservations list and
In House. It looks at everything the desk may have in hand: the booking's number and the platform's, the guest, who comes
with them, the room, its type, the channel, the company, the agency, the group and who booked; and, for whoever may see a
guest's details, the phone, the email and the document."""

# No `from __future__ import annotations` here: with it Frappe does not check that `property` is a text.
import re

import frappe
from frappe.utils import cint

from kamra.authz import require_perm
from kamra.reads import reads_only

MOST = 200
_NUMBERS = re.compile(r"[+(]?\d[\d().\-/]*")
_TEXTS = ("r.guest_name", "g.full_name", "rt.room_type_name", "r.channel", "c.company_name", "ta.agent_name",
          "gb.group_name", "r.booked_by_name", "rm.room_number")


@frappe.whitelist()
@require_perm("Reservation", "read")  # as the list it searches: the night auditor has it too
@reads_only
def search(property: str, query: str, status: str | None = None, from_date: str | None = None,
           to_date: str | None = None, among: list | str | None = None) -> list:
	"""The names of the reservations `query` finds, 200 at most: the one of that very number first, then the latest
	arrivals. `status`, `from_date` and `to_date` (of the arrival) are the filters of the list. `among`: only these ones,
	whatever how many (the stays on the screen of In House). Not an agent tool."""
	return matching(property, query, status, from_date, to_date, frappe.parse_json(among) if among is not None else None)


def matching(property, query, status=None, from_date=None, to_date=None, among=None, limit=MOST) -> list:
	words = (query or "").split()[:8]
	if not words or (among is not None and not among):
		return []
	values = {"property": property}
	where = ["r.property = %(property)s"]
	for column, sign, value in (("r.status", "=", status), ("r.check_in_date", ">=", from_date),
	                            ("r.check_in_date", "<=", to_date), ("r.name", "in", among and tuple(map(str, among)))):
		if value:
			where.append(f"{column} {sign} {_kept(values, value)}")
	# searching must not be a way to find out what the user may not see
	contact = bool(frappe.has_permission("Guest", "handle_guests", ignore_share_permissions=True))
	where += [_found(run, property, contact, values) for run in _runs(words)]
	whole = " ".join(words)
	first = f"r.name = {_kept(values, whole)} or r.ota_ref = {_kept(values, whole)}"
	if _digits_only(whole):
		first += f" or {_is_number(whole, values)}"
	limit = "" if among is not None else f"limit {cint(limit) or MOST}"
	return frappe.db.sql_list(  # nosemgrep: frappe-sql-format-injection -- every value is a parameter; the rest is written here
		f"""select r.name from `tabReservation` r
		left join `tabGuest` g on g.name = r.guest
		left join `tabRoom` rm on rm.name = r.room
		left join `tabRoom Type` rt on rt.name = r.room_type
		left join `tabCorporate Account` c on c.name = r.company
		left join `tabTravel Agent` ta on ta.name = r.travel_agent
		left join `tabGroup Booking` gb on gb.name = r.group_booking
		where {" and ".join(where)}
		order by ({first}) desc, r.check_in_date desc, r.name desc {limit}""", values)


def _kept(values: dict, value) -> str:
	key = f"v{len(values)}"
	values[key] = value
	return f"%({key})s"


def _like(values: dict, text: str) -> str:
	return "like " + _kept(values, "%" + re.sub(r"([\\%_])", r"\\\1", text) + "%")


def _digits_only(text: str) -> bool:
	return text.isascii() and text.isdigit()


def _runs(words: list) -> list[list]:
	"""The words, with the numbers that follow each other together: «099 123 456» is one phone."""
	out = []
	for word in words:
		if out and _NUMBERS.fullmatch(word) and _NUMBERS.fullmatch(out[-1][-1]):
			out[-1].append(word)
		else:
			out.append([word])
	return out


def _found(run: list, property: str, contact: bool, values: dict) -> str:
	each = " and ".join(_word(word, contact, values) for word in run)
	joined = "".join(run)
	ways = [f"({each})"]
	bare = re.sub(r"[^0-9A-Za-z]", "", joined)
	if len(bare) >= 5 and re.search(r"\d", bare):
		like = _like(values, bare)  # a number written with dots, dashes or spaces
		ways.append(f"r.ota_ref {like}")
		if contact:
			ways += [f"{_only('g.id_number', '0-9A-Za-z')} {like}",
			         _companion(f"{_only('o.id_number', '0-9A-Za-z')} {like}")]
	if contact and all(_NUMBERS.fullmatch(word) for word in run):
		for number in _phone_numbers(joined, property):
			like = _like(values, number)
			ways += [f"{_only(f'{column}', '0-9')} {like}" for column in ("g.phone", "r.booked_by_phone")]
			ways.append(_companion(f"{_only('o.phone', '0-9')} {like}"))
	return f"({' or '.join(ways)})"


def _word(word: str, contact: bool, values: dict) -> str:
	like = _like(values, word)
	ways = [f"{column} {like}" for column in _TEXTS]
	ways += [_companion(f"o.full_name {like}"), f"r.room = {_kept(values, word)}"]
	if not _digits_only(word):
		ways += [f"r.name {like}", f"r.ota_ref {like}"]
		if sources := _sources(word):
			ways.append(f"r.source in {_kept(values, sources)}")
	elif len(word) < 4:  # «31» is booking 31, not every number with a 31 in it
		ways.append(_is_number(word, values))
	else:  # of the number alone: «2026» is not every booking of the year
		ways += [f"substring_index(r.name, '-', -1) {like}", f"r.ota_ref {like}"]
	if contact and re.search(r"[^\W\d_]", word):
		# only what goes before the @, or «booking» would find every address the platforms make up
		ways.append(f"g.email {like}" if "@" in word else f"substring_index(g.email, '@', 1) {like}")
	return f"({' or '.join(ways)})"


def _is_number(digits: str, values: dict) -> str:
	return f"r.name regexp {_kept(values, f'-0*{digits.lstrip(chr(48)) or 0}$')}"


def _companion(condition: str) -> str:
	return f"r.name in (select o.parent from `tabStay Occupant` o where o.parenttype = 'Reservation' and {condition})"


def _only(column: str, characters: str) -> str:
	return f"regexp_replace(coalesce({column}, ''), '[^{characters}]', '')"


def _sources(word: str) -> tuple:
	"""The sources («Website», «Phone»…) whose name, also in the language of the user, starts with the word."""
	word = word.casefold()
	options = (frappe.get_meta("Reservation").get_field("source").options or "").split("\n")
	return tuple(s for s in options if len(word) > 2 and s
	             and any(name.casefold().startswith(word) for name in (s, frappe._(s))))


def _phone_numbers(typed: str, property: str) -> set[str]:
	"""How a phone may be kept, without its country: «099 123 456» is +598 99 123 456. A part of it is looked for from six
	digits on."""
	from kamra.phone import _parsed, region_for, same_line
	digits = re.sub(r"\D", "", typed)
	number = _parsed(typed, region_for(property))[1] if len(digits) > 6 else None
	if number:
		country = str(number.country_code)
		return {line[len(country):] for line in same_line(f"{country}{number.national_number}")}
	digits = digits.lstrip("0")
	return {digits} if len(digits) >= 6 else set()
