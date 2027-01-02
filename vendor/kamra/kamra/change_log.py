# Copyright (c) 2026, Hotel Roosevelt and contributors
# For license information, please see license.txt

"""What a document's change log (Version) says, as the values the document had.

Frappe keeps each change as it was shown to whoever saved it
(version.get_diff, formatters.format_value): a Select translated into the
language in use ("Confirmado", "Cancelado") and a date in the site's format.
Compared with the option itself ("Confirmed"), a change saved in Spanish is
never found. Whoever reads a Select from the log reads it through here."""

from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime

import frappe
from frappe.utils import getdate
from frappe.utils.caching import request_cache


@dataclass(frozen=True)
class Saved:
	"""One save of a document: when, by whom and [(field, old, new)]."""

	at: datetime
	by: str
	rows: tuple[tuple, ...]


@request_cache
def _words(doctype: str, fieldname: str) -> dict[str, set[str]]:
	"""{word: the options it stands for}, in every language the panel or the
	site offers and whatever the context of the translation: one word has
	several in a catalog ("Confirmado", "Confirmada"), and which one was in
	force when the change was saved is not written down."""
	from frappe.translate import get_all_languages, get_all_translations

	from kamra.languages import known_codes

	options = {o for o in (frappe.get_meta(doctype).get_field(fieldname).options or "").split("\n") if o}
	words = defaultdict(set)
	for lang in sorted({*get_all_languages(), *known_codes()}):
		for key, shown in get_all_translations(lang).items():
			# a catalog's key is the text, or "text:context"
			if (option := key.partition(":")[0]) in options:
				words[shown].add(option)
	return words


def real_value(doctype: str, fieldname: str, shown):
	"""The value a field had, from how the log shows it. None when a Select's
	word is none of its options in any language, or is the word for two of
	them: nobody can tell which, and the reader must not guess."""
	field = frappe.get_meta(doctype).get_field(fieldname)
	if not field or not shown or not isinstance(shown, str):
		return shown
	if field.fieldtype == "Date":
		return _day(shown)
	if field.fieldtype != "Select" or shown in (field.options or "").split("\n"):
		return shown
	meant = _words(doctype, fieldname).get(shown) or ()
	return next(iter(meant)) if len(meant) == 1 else None


def _day(shown: str) -> date | None:
	from frappe.utils.dateutils import parse_date
	try:
		return getdate(parse_date(shown))
	except Exception:
		return None


def saved_changes(doctype: str, names, fields) -> dict[str, list[Saved]]:
	"""{document: its saves that touched any of `fields`, oldest first}, with
	the real values."""
	names = tuple(names)
	if not names:
		return {}
	out: dict[str, list[Saved]] = {}
	for v in frappe.db.sql(
		"""
		SELECT docname, owner, creation, data FROM `tabVersion`
		WHERE ref_doctype = %(doctype)s AND docname IN %(names)s
		ORDER BY creation
		""", {"doctype": doctype, "names": names}, as_dict=True):
		try:
			changed = (json.loads(v.data or "{}") or {}).get("changed") or []
		except (TypeError, ValueError, AttributeError):
			continue
		rows = tuple((r[0], real_value(doctype, r[0], r[1]), real_value(doctype, r[0], r[2]))
		             for r in changed if r and len(r) >= 3 and r[0] in fields)
		if rows:
			out.setdefault(v.docname, []).append(Saved(v.creation, v.owner, rows))
	return out
