"""Endpoint authorization - Frappe checks doctype permissions on ORM
paths, but raw-SQL reads and db.set_value writes sail past them. Every
whitelisted Kamra endpoint therefore declares who may call it - and,
for staff restricted to some properties, which properties it may touch."""

import inspect
import json
import posixpath
import re
from collections.abc import Set
from contextlib import contextmanager
from functools import wraps

import frappe
from frappe import _
from frappe.utils import cint, now_datetime

ADMIN = ("System Manager", "Administrator", "Hotel Admin")

# IT / site admins only - deliberately EXCLUDES the Hotel Admin business role.
# For user management, developer settings and API keys.
IT_ADMIN = ("System Manager", "Administrator")

# defaults - each property can change them in Settings -> Finance
PIN_MAX_ATTEMPTS = 5
PIN_LOCK_MINUTES = 15


def _pin_policy(property: str | None) -> tuple[int, int]:
	"""(max wrong attempts, lock / unlock-window minutes) for a property."""
	from kamra.settings import get_setting
	return (int(get_setting(property, "pin_max_attempts", PIN_MAX_ATTEMPTS)),
	        int(get_setting(property, "pin_lock_minutes", PIN_LOCK_MINUTES)))


@contextmanager
def act_as(user: str):
	"""Run a block as another user (e.g. the governed agent@kamra.local) and
	hand the caller's own session back untouched afterwards.

	Switching user rewrites the live session in place - sid becomes the
	user name and session.data (csrf_token, expiry, ...) is wiped. A plain
	set_user(me) afterwards keeps the user but not the rest, and Frappe's
	after-request Session.update() then caches that wiped record under the
	real sid: the staff member's next call resolves to "User None" and the
	SPA drops to the login screen. Snapshot and restore the session instead."""
	session = frappe.local.session
	saved = dict(session)
	form_dict = frappe.local.form_dict
	frappe.set_user(user)  # nosemgrep: frappe-setuser -- callers authorize first and scope what runs as this user
	try:
		yield
	finally:
		frappe.set_user(saved.get("user"))  # nosemgrep: frappe-setuser -- restoring the caller's own user
		session.clear()
		session.update(saved)
		frappe.local.form_dict = form_dict


def require_it_admin(fn):
	"""Stricter than require_roles: System / site administrators only, not the
	Hotel Admin (GM) business role. Place below @frappe.whitelist()."""

	@wraps(fn)
	def guarded(*args, **kwargs):
		if not set(IT_ADMIN) & set(frappe.get_roles()):
			frappe.throw(
				_("Needs a System / site administrator (IT)."), frappe.PermissionError)
		return fn(*args, **kwargs)

	return guarded


# Endpoint argument name -> the doctype(s) it names. Each carries a
# `property` link, so the guard can tell which hotel a call reaches into.
# Several candidates are tried in order (their naming series don't collide).
SCOPED_ARGS = {
	"reservation": ("Reservation", "POS Table Reservation"),
	"folio": ("Folio",), "from_folio": ("Folio",), "to_folio": ("Folio",),
	"folios": ("Folio",), "allowance_request": ("Allowance Request",),
	"group_booking": ("Group Booking",), "group": ("Group Booking",),
	"order": ("POS Order", "Laundry Order"),
	"outlet": ("POS Outlet",),
	"room": ("Room",), "new_room": ("Room",),
	"task": ("Housekeeping Task", "Banquet Function Task"),
	"function": ("Venue Booking",),
	"venue": ("Venue",),
	"menu": ("Banquet Menu",),
	"menu_item": ("Menu Item",),
	"service_item": ("Banquet Service Item",),
	"ingredient": ("Ingredient",),
	"session": ("Cashier Session",),
	"cashier_terminal": ("Cashier Terminal",), "to_terminal": ("Cashier Terminal",),
	"cash_office": ("Cashier Terminal",), "transfer": ("Cash Transfer",),
	"ticket": ("Service Ticket",),
	"account": ("City Ledger Account",),
	"connection": ("Channel Manager Connection", "Channel Provider Connection"),
	# chain-wide: checked by stay history (assert_guest_access), not a link
	"guest": ("Guest",),
}


def restricted_properties(user: str | None = None) -> set[str] | None:
	"""The properties the user (default: current) is limited to by Frappe
	User Permissions, or None when they aren't restricted (they see them all).
	Opt-in strict scope requires everyone but Administrator / System Manager
	to have explicit Property permissions."""
	from frappe.core.doctype.user_permission.user_permission import get_user_permissions
	user = user or frappe.session.user
	perms = get_user_permissions(user).get("Property")
	if perms:
		return {p.get("doc") for p in perms}
	if _strict_scope() and not (user == "Administrator" or "System Manager" in frappe.get_roles(user)):
		return set()
	return None


def _strict_scope() -> bool:
	return bool(cint(frappe.conf.get("kamra_strict_property_scope")))


# Guests' stays, bills and tills. A role may act on them through one of
# Kamra's functions (a Permission Type, whose DocPerm row Frappe only accepts
# with `select`) without reading them: that `select` must list nothing, or it
# names every guest and filters by any field.
_NOT_LISTED_BY_SELECT = ("Reservation", "Folio", "Cashier Session")


def property_query_conditions(user: str | None = None, doctype: str | None = None) -> str:
	"""permission_query_conditions hook for property-linked doctypes. Under
	strict scope a user without Property permissions lists none, not every
	hotel; otherwise Frappe's own User Permissions apply as before. Whoever
	holds only `select` on a stay, a bill or a till lists none either."""
	if doctype in _NOT_LISTED_BY_SELECT and frappe.only_has_select_perm(doctype, user=user):
		return "1=0"
	if not _strict_scope() or not doctype:
		return ""
	allowed = restricted_properties(user)
	if allowed is None:
		return ""
	if not allowed:
		return "1=0"
	props = ", ".join(frappe.db.escape(p) for p in sorted(allowed))
	return f"`tab{doctype}`.`property` IN ({props})"


def copilot_query_conditions(user: str | None = None, doctype: str | None = None) -> str:
	"""Copilot chats are their owner's (System Manager aside), as _own_convo
	says. Frappe's if_owner rows did this on lists until the Permission Type
	rows (which need `select`) arrived: any non-if_owner select drops the
	owner filter, so it is stated here instead (property scope is a
	separate hook alongside)."""
	user = user or frappe.session.user
	if user == "Administrator" or "System Manager" in frappe.get_roles(user):
		return ""
	return f"`tabCopilot Conversation`.`owner` = {frappe.db.escape(user)}"


def property_has_permission(doc, ptype: str | None = None, user: str | None = None,
                            debug: bool = False) -> bool:
	"""has_permission hook matching property_query_conditions for single
	records. Frappe treats a falsy return as a deny."""
	if not _strict_scope():
		return True
	allowed = restricted_properties(user)
	return allowed is None or doc.get("property") in allowed


# A connection pushes and pulls one property's channel data; these doctypes
# hang from it and carry no property of their own.
_CONNECTION_DOCTYPES = ("Channel Manager Connection", "Channel Provider Connection")


def _connection_link(doctype: str) -> tuple[str, str] | None:
	"""(fieldname, connection doctype) of the doctype's link to a channel
	connection."""
	for df in frappe.get_meta(doctype).get("fields", {"fieldtype": "Link"}):
		if df.options in _CONNECTION_DOCTYPES:
			return df.fieldname, df.options
	return None


def connection_query_conditions(user: str | None = None, doctype: str | None = None) -> str:
	"""permission_query_conditions hook for doctypes that belong to a property
	through their channel connection (Channel ARI State, Channel Room
	Mapping...). Property User Permissions only bite on a Property link, so
	this applies the user's properties - restricted or strict scope - to the
	connection's: the rows of another hotel's connection are not listed."""
	allowed = restricted_properties(user)
	if allowed is None or not doctype:
		return ""
	link = _connection_link(doctype)
	if not allowed or not link:
		return "1=0"
	field, target = link
	props = ", ".join(frappe.db.escape(p) for p in sorted(allowed))
	return (f"`tab{doctype}`.`{field}` IN (SELECT `name` FROM `tab{target}`"
	        f" WHERE `property` IN ({props}))")


def connection_has_permission(doc, ptype: str | None = None, user: str | None = None,
                              debug: bool = False) -> bool:
	"""has_permission hook matching connection_query_conditions: read, write
	or create a row only if its connection is at a property the user may
	access (the connection it points to now, also on a save that moves it)."""
	allowed = restricted_properties(user)
	if allowed is None:
		return True
	link = _connection_link(doc.doctype)
	if not link:
		return False
	field, target = link
	connection = doc.get(field)
	if not connection:
		return True  # nothing to reach into yet; the link is mandatory on save
	return frappe.db.get_value(target, connection, "property") in allowed


def assert_property_access(property: str | None):
	"""Refuse a call aimed at a property the user isn't permitted for."""
	allowed = restricted_properties()
	if property and allowed is not None and property not in allowed:
		frappe.throw(_("You don't have access to {0}.").format(property),
		             frappe.PermissionError)


def assert_record_access(doctype: str, name: str | None):
	"""Same guard for a record: refuse it when it belongs to a property
	the user can't access."""
	if not name or restricted_properties() is None:
		return
	if frappe.get_meta(doctype).has_field("property"):
		assert_property_access(
			frappe.db.get_value(doctype, name, "property"))


def assert_guest_access(guest: str | None):
	"""Guest profiles are shared across the chain, so a guest has no single
	property. A restricted user may open one only if the guest has stayed
	(or is booked) at one of their properties, or has no stays yet."""
	allowed = restricted_properties()
	if not guest or allowed is None:
		return
	props = set(frappe.get_all("Reservation", filters={"guest": guest},
	                           pluck="property", distinct=True))
	if props and not props & allowed:
		frappe.throw(_("You don't have access to this guest."),
		             frappe.PermissionError)


def can_see_guest(guest: str | None) -> bool:
	"""assert_guest_access as a question: no error, and no message left behind
	for the screen."""
	try:
		assert_guest_access(guest)
	except frappe.PermissionError:
		frappe.clear_last_message()
		return False
	return True


def hidden_blacklist_message() -> str:
	"""The refusal for someone who may not see the blacklisted profile: neither
	who it is nor why they are listed."""
	return _("This phone number belongs to a blacklisted guest. Only a Hotel Admin "
	         "can book them, with a reason.")


def guest_scope_sql(alias: str = "g") -> tuple[str, dict]:
	"""SQL condition + params limiting a Guest query to the guests a
	restricted user may see (see assert_guest_access); ("1=1", {}) when
	the user isn't restricted."""
	allowed = restricted_properties()
	if allowed is None:
		return "1=1", {}
	return (
		f"(EXISTS (SELECT 1 FROM `tabReservation` gs WHERE gs.guest = {alias}.name"
		f" AND gs.property IN %(scope_properties)s)"
		f" OR NOT EXISTS (SELECT 1 FROM `tabReservation` gn"
		f" WHERE gn.guest = {alias}.name))",
		{"scope_properties": tuple(sorted(allowed)) or ("",)},
	)


def guest_query_conditions(user: str | None = None, doctype: str | None = None) -> str:
	"""permission_query_conditions hook for Guest. Guest has no property
	link, so User Permissions alone don't limit it: without this, Frappe's
	own REST (/api/resource/Guest, frappe.client.get_list) and Desk list
	every guest in the chain to a property-restricted user. Same rule as
	guest_scope_sql."""
	allowed = restricted_properties(user)
	if allowed is None:
		return ""
	props = ", ".join(frappe.db.escape(p) for p in sorted(allowed)) or "''"
	return (
		f"(EXISTS (SELECT 1 FROM `tabReservation` gs WHERE gs.guest = `tabGuest`.name"
		f" AND gs.property IN ({props}))"
		" OR NOT EXISTS (SELECT 1 FROM `tabReservation` gn"
		" WHERE gn.guest = `tabGuest`.name))"
	)


def guest_has_permission(doc, ptype: str | None = None, user: str | None = None,
                         debug: bool = False) -> bool:
	"""has_permission hook for Guest (single-document reads, writes and
	private ID-file downloads). Frappe treats any falsy return as a deny,
	so this must return True explicitly to allow."""
	allowed = restricted_properties(user)
	if allowed is None or not doc.name or doc.is_new():
		return True
	props = set(frappe.get_all("Reservation", filters={"guest": doc.name},
	                           pluck="property", distinct=True))
	return not props or bool(props & allowed)


# The permission that opens a guest's private files on screen, by the record
# they hang from (api.id_document_image, guest_documents.guest_file). A file
# attached to another document follows that document: the copy of an ID kept
# with an invoice, as its proof, is for who reads the invoice, finance included.
_GUEST_FILES = {"Reservation": "handle_stays", "Guest": "handle_guests"}
# The photos of a conversation, for who opens the conversation: finance reads the table, not what was said. Apart:
# they are nobody's documents, and _is_guest_document looks for those in the tables above.
_CONVERSATION_FILES = {"WhatsApp Message": "reply_messages"}


def file_has_permission(doc, ptype: str | None = None, user: str | None = None,
                        debug: bool = False) -> bool:
	"""has_permission hook for File, on top of Frappe's own: reading a stay or
	a guest is not enough to download their ID scans, signatures and photos.
	Frappe's download does not ask this hook: GuestFiles does. And whoever put a
	guest's document in does not delete it, as Frappe would let them: only who
	has "Delete document" (id_documents.admin_only)."""
	if ptype == "delete" and _is_guest_document(doc) and not _deletes_documents(user):
		return False
	needs = {**_GUEST_FILES, **_CONVERSATION_FILES}.get(doc.attached_to_doctype)
	if not needs or not doc.is_private:
		return True
	return bool(frappe.has_permission(doc.attached_to_doctype, needs, user=user or frappe.session.user,
	                                  ignore_share_permissions=True))


def _deletes_documents(user: str | None = None) -> bool:
	from kamra.api import _is_admin
	return _is_admin(user)


def _is_guest_document(file) -> bool:
	"""Whether a File is an identity document, a visa or an address proof of a stay or a profile: not a photo of the
	person, nor any other paper somebody attached there."""
	doctype, name = file.attached_to_doctype, file.attached_to_name
	if doctype not in _GUEST_FILES or not name:
		return False
	from kamra.guest_documents import GUEST_FILES
	from kamra.id_documents import DOC_FIELD
	fields = [DOC_FIELD] if doctype == "Reservation" else [f for kind, f in GUEST_FILES.items() if kind != "photo"]
	if file.attached_to_field in fields:
		return True
	# an occupant's names no field (api.upload_occupant_id); by its name, it is one also if the row lost its address
	if doctype == "Reservation" and ((file.file_name or "").startswith("occupant-id-") or file.file_url and frappe.db.exists(
			"Stay Occupant", {"parenttype": doctype, "parent": name, "id_file": file.file_url})):
		return True
	return bool(file.file_url) and file.file_url in (frappe.db.get_value(doctype, name, fields, as_dict=True) or {}).values()


class GuestFiles:
	"""Mixed into Frappe's File (hooks.extend_doctype_class). /private/files/...
	and download_file ask only is_downloadable, which goes by reading the record
	the file hangs from. And whoever may not download a private file must not
	reach it through a File row of their own (by its address, with or without
	the site's, or only by its name) nor make it public. Nor does whoever may not
	delete a guest's document (file_has_permission) take it off its record first."""

	_WHAT_IT_IS = ("attached_to_doctype", "attached_to_name", "attached_to_field", "file_url", "file_name", "is_private")

	def is_downloadable(self):
		return bool(super().is_downloadable() and file_has_permission(self, "read"))

	def validate_private_file_access(self):  # on insert, and when the address changes
		super().validate_private_file_access()
		if self.file_url or not self.content:
			self._refuse_unless_downloadable(self._private_url())

	def validate(self):
		before = self.get_doc_before_save()
		if before and not self.flags.ignore_permissions and any(map(self.has_value_changed, self._WHAT_IT_IS)) \
				and _is_guest_document(before) and not _deletes_documents():
			raise frappe.PermissionError
		if self.get_doc_before_save() and any(map(self.has_value_changed, ("file_url", "file_name", "is_private"))):
			self._refuse_unless_downloadable(self._private_url())
		super().validate()

	def handle_is_private_changed(self):
		# making it public moves whatever private file has that name
		if self.get_doc_before_save() and not cint(self.is_private) and self.file_url:
			url = "/private/files/" + self.file_url.split("/")[-1]
			self._refuse_unless_downloadable(url)
			self._refuse_if_a_document({"file_url": url})
		# and either way Frappe takes to the new address every row with this content_hash, which its owner writes
		if self.content_hash and self.get_doc_before_save():
			self._refuse_if_a_document({"content_hash": self.content_hash, "name": ["!=", self.name]})
		super().handle_is_private_changed()

	def _refuse_if_a_document(self, filters: dict):
		if not _deletes_documents() and any(map(_is_guest_document, frappe.get_all("File", filters=filters,
				fields=["attached_to_doctype", "attached_to_name", "attached_to_field", "file_name", "file_url"]))):
			raise frappe.PermissionError

	def _delete_file_on_disk(self):
		# Frappe goes by content_hash and deletes the thumbnail always, and any row's owner writes its hash, its
		# thumbnail and its address: what another row opens stays
		if self._another_row_opens(self.thumbnail_url):
			self.thumbnail_url = None
		if self._another_row_opens(self.file_url):
			return self.delete_file_data_content(only_thumbnail=True)
		super()._delete_file_on_disk()

	def _another_row_opens(self, address: str | None) -> bool:
		"""Whether what Frappe would delete for `address` (file.utils.delete_file: by its last part) is another row's."""
		parts = (address or "").strip("/").split("/")
		url = ("/files/" if parts[0] == "files" else "/private/files/") + parts[-1]
		return bool(parts[-1] and frappe.db.exists("File", {"file_url": url, "name": ["!=", self.name]}))

	def _private_url(self) -> str | None:
		"""The address of the private file this row opens (File.get_full_path)."""
		url = self.file_url or (f"/private/files/{self.file_name}" if cint(self.is_private) else "")
		if self.is_folder or "/files/" not in url:
			return None
		path = re.sub(r"^https?://[^/]*", "", url)
		if ".." in path.split("/"):
			raise frappe.PermissionError
		path = re.sub("/+", "/", posixpath.normpath(path))
		return path if path.startswith("/private/files/") else None

	def _refuse_unless_downloadable(self, url: str | None):
		rows = url and frappe.get_all("File", filters={"file_url": url, "is_private": 1}, pluck="name")
		if rows and not any(frappe.get_doc("File", name).is_downloadable() for name in rows):
			raise frappe.PermissionError


@frappe.whitelist()
def zip_files(files: str):
	"""Frappe's zip of several files, with only the ones the user may download."""
	from frappe.core.api.file import zip_files as zip_them
	names = [f for f in frappe.parse_json(files) if isinstance(f, str)]
	return zip_them(frappe.as_json([f for f in names if frappe.get_doc("File", f).is_downloadable()]))


def restricted_out_of_history(doc, method: str | None = None) -> bool:
	"""Version's before_insert: Frappe's form hands a booking's history to anyone
	who reads the booking, so what only an administrator reads in it (permlevel:
	the pre-check-in link, the signature, the key cards, the ID scan) is not
	written there. Nor, in a service ticket's, its booking and its guest, which
	housekeeping does not read. True when something was taken out."""
	if doc.ref_doctype not in ("Reservation", "Service Ticket"):
		return False
	data = frappe.parse_json(doc.data or "{}")
	hidden = {df.fieldname for df in frappe.get_meta(doc.ref_doctype).fields if df.permlevel}
	kept = [c for c in data.get("changed") or [] if c[0] not in hidden]
	if len(kept) == len(data.get("changed") or []):
		return False
	doc.data = frappe.as_json({**data, "changed": kept}, indent=None, separators=(",", ":"))
	return True


@frappe.whitelist()
def client_get(doctype: str, name: str | int | None = None,
               filters: str | list | dict | None = None, parent: str | None = None):
	"""Frappe's `get` finds a record by any filter, also by a field the user may
	not read: housekeeping could ask for the ticket whose guest starts with "Z",
	letter by letter. A ticket is looked up as in a list, which does ask."""
	from frappe.client import get
	if doctype == "Service Ticket" and filters and not name:
		found = frappe.get_list(doctype, filters=frappe.parse_json(filters), pluck="name", limit_page_length=1)
		if not found:
			raise frappe.DoesNotExistError
		name, filters = found[0], None
	return get(doctype, name, filters, parent)


@frappe.whitelist(methods=["POST"])
def make_communication(**kwargs):
	"""Frappe's free email (any recipient, sender, subject and text, asking only
	`email` on any one record) goes out from the hotel's own mailbox: only an
	administrator may write one. Staff write to guests from Kamra's screens."""
	frappe.only_for(ADMIN)
	from frappe.core.doctype.communication.email import make
	kwargs.pop("cmd", None)
	return make(**kwargs)


def itinerary_query_conditions(user: str | None = None, doctype: str | None = None) -> str:
	"""permission_query_conditions hook for Itinerary. A trip has no property
	of its own; a restricted user sees it only when every leg is at a
	property they may access (kamra.crs._itinerary, same rule), and never
	while it has no leg at all (nothing says which hotel it belongs to)."""
	allowed = restricted_properties(user)
	if allowed is None:
		return ""
	props = ", ".join(frappe.db.escape(p) for p in sorted(allowed)) or "''"
	return (
		"EXISTS (SELECT 1 FROM `tabReservation` il0"
		" WHERE il0.itinerary = `tabItinerary`.name)"
		" AND NOT EXISTS (SELECT 1 FROM `tabReservation` il"
		" WHERE il.itinerary = `tabItinerary`.name"
		f" AND il.property NOT IN ({props}))"
	)


def itinerary_has_permission(doc, ptype: str | None = None, user: str | None = None,
                             debug: bool = False) -> bool:
	"""has_permission hook for Itinerary (Desk, /api/resource): same rule
	as itinerary_query_conditions. Must return True explicitly to allow."""
	allowed = restricted_properties(user)
	if allowed is None or not doc.name or doc.is_new():
		return True
	props = set(frappe.get_all("Reservation", filters={"itinerary": doc.name},
	                           pluck="property", distinct=True))
	return bool(props) and props <= allowed


def _values(value) -> list[str]:
	if isinstance(value, str) and value.startswith("["):
		try:
			value = json.loads(value)
		except ValueError:
			return [value]
	if isinstance(value, (list, tuple)):
		return [v for v in value if isinstance(v, str)]
	return [value] if isinstance(value, str) else []


def _enforce_property_scope(fn, args, kwargs, scope: dict):
	"""Check every argument that names a property-scoped record. A no-op
	for unrestricted users; unknown names are left for the endpoint's own
	not-found handling."""
	allowed = restricted_properties()
	if allowed is None:
		return
	try:
		bound = inspect.signature(fn).bind_partial(*args, **kwargs).arguments
	except TypeError:
		bound = kwargs
	for arg, value in bound.items():
		if arg == "property":
			assert_property_access(value if isinstance(value, str) else None)
			continue
		doctypes = scope.get(arg) or SCOPED_ARGS.get(arg)
		if not doctypes:
			continue
		if isinstance(doctypes, str):
			doctypes = (doctypes,)
		if doctypes == ("Guest",):
			for name in _values(value):
				assert_guest_access(name)
			continue
		for name in _values(value):
			for dt in doctypes:
				prop = frappe.db.get_value(dt, name, "property")
				if prop:
					assert_property_access(prop)
					break


def assert_args_in_property(kwargs: dict, property: str) -> None:
	"""An agent pinned to one property (an MCP grant) reaches only that
	property's records: a different `property`, or a record id (see
	SCOPED_ARGS) owned by another property, is refused even when the user
	may see that property elsewhere. Its admin's AI switches were never
	checked for it. Guests belong to the whole chain and are left alone."""
	for arg, value in kwargs.items():
		if arg == "property":
			if value and value != property:
				frappe.throw(f"This connection works for {property} only, not {value}.",
				             frappe.PermissionError)
			continue
		doctypes = SCOPED_ARGS.get(arg)
		if not doctypes or doctypes == ("Guest",):
			continue
		for name in _values(value):
			for dt in doctypes:
				owner = frappe.db.get_value(dt, name, "property")
				if owner:
					if owner != property:
						frappe.throw(f"{name} belongs to another property, not {property}.",
						             frappe.PermissionError)
					break


def perm_roles(doctype: str, ptype: str) -> frozenset:
	"""Roles granted `ptype` on `doctype` right now: DocPerm, or the site's
	Custom DocPerm when Role Permission Manager has edited the doctype."""
	return frozenset({p.role for p in frappe.get_meta(doctype).permissions
	                  if cint(p.get(ptype)) and not cint(p.permlevel)} | {"Administrator"})


class PermRoles(Set):
	"""`fn._kamra_roles` for a require_perm endpoint: a live, read-only view
	of perm_roles, so the MCP tool list, the in-app copilot and the tests
	follow Role Permission Manager edits without knowing about them."""

	__slots__ = ("doctype", "ptype")

	def __init__(self, doctype: str, ptype: str):
		self.doctype, self.ptype = doctype, ptype

	@classmethod
	def _from_iterable(cls, it):
		return frozenset(it)

	def __contains__(self, role):
		return role in perm_roles(self.doctype, self.ptype)

	def __iter__(self):
		return iter(perm_roles(self.doctype, self.ptype))

	def __len__(self):
		return len(perm_roles(self.doctype, self.ptype))

	def __repr__(self):
		return f"PermRoles({self.doctype!r}, {self.ptype!r})"


def require_perm(doctype: str, ptype: str, scope: dict | None = None):
	"""Allow a whitelisted action to whoever holds permission `ptype` on
	`doctype` - Frappe's own role permissions (DocPerm / Custom DocPerm),
	so a hotel changes who may do it in Role Permission Manager. Usage -
	below the whitelist decorator:

	    @frappe.whitelist()
	    @require_perm("Reservation", "check_in_out")
	    def check_in(...): ...

	`ptype` is usually a custom Permission Type (kamra/kamra/permission_type)
	named for the action. The check is at doctype level, ignoring shares
	(sharing one folio must not unlock an action on every folio); record
	access is property scope, enforced exactly as require_roles does (see
	_enforce_property_scope and `scope`). Administrator always passes.
	"""
	scope = scope or {}

	def deco(fn):
		@wraps(fn)
		def guarded(*args, **kwargs):
			if not frappe.has_permission(doctype, ptype,
			                             ignore_share_permissions=True):
				# every role that holds it; IT always may, so it isn't listed
				shown = sorted(perm_roles(doctype, ptype) - set(IT_ADMIN))
				frappe.throw(
					_("Not permitted - needs one of: {0}.").format(role_names(shown))
					if shown else _("Not permitted - needs IT (System Manager)."),
					frappe.PermissionError)
			_enforce_property_scope(fn, args, kwargs, scope)
			return fn(*args, **kwargs)
		guarded._kamra_perm = (doctype, ptype)
		# introspectable RBAC: Kamra Agent filters its tool list by this
		guarded._kamra_roles = PermRoles(doctype, ptype)
		return guarded
	return deco


def role_names(roles) -> str:
	"""Roles as the reader's screens call them, for a refusal."""
	return ", ".join(_(r, context="role") for r in sorted(roles))


def require_roles(*roles, scope: dict | None = None):
	"""Legacy: a fixed role list that a hotel can't change. Use require_perm
	for new endpoints (kamra/tests/test_rbac.py fails on any left in Kamra).
	Allow the listed roles (plus admins). Usage - below the
	whitelist decorator so the registered function is the guarded one:

	    @frappe.whitelist()
	    @require_roles("Front Desk", "Kamra Agent")
	    def check_in(...): ...

	It also enforces property scope: a user restricted to some properties
	can't pass a `property`, or a record id (see SCOPED_ARGS), that belongs
	to another one. `scope` adds endpoint-specific arguments, e.g.
	scope={"name": "Hurdle Rate"}. A "Guest" scope checks guest visibility
	(assert_guest_access) instead, since guests belong to the whole chain.
	"""
	allowed = set(roles) | set(ADMIN)
	scope = scope or {}
	# a housekeeping supervisor can do everything an attendant can
	if "Housekeeping" in allowed:
		allowed.add("Housekeeping Supervisor")

	def deco(fn):
		@wraps(fn)
		def guarded(*args, **kwargs):
			if not allowed & set(frappe.get_roles()):
				frappe.throw(
					_("Not permitted - needs one of: {0}.").format(role_names(roles))
					if roles else _("Not permitted - needs Hotel Admin."),
					frappe.PermissionError)
			_enforce_property_scope(fn, args, kwargs, scope)
			return fn(*args, **kwargs)
		# introspectable RBAC: Kamra Agent filters its tool list by this
		guarded._kamra_roles = allowed
		return guarded
	return deco


def _pin_locked(doc) -> bool:
	if not doc.get("locked_until"):
		return False
	return now_datetime() < doc.locked_until


def is_agent_identity() -> bool:
	"""The caller IS an agent (the Kamra Agent role, e.g. agent@kamra.local
	under act_as), Administrator, or a gated replay. Not a human working
	through the copilot or MCP: those calls only carry
	frappe.flags.kamra_agent_call, and still need the human's PIN and till."""
	if getattr(frappe.flags, "kamra_gate_bypass", False):
		return True
	return frappe.session.user == "Administrator" or "Kamra Agent" in frappe.get_roles()


def require_cashier_pin(property: str, pin=None):
	"""The walk-up-to-an-unlocked-terminal guard: money actions re-confirm
	WHO is acting with a personal PIN, even inside a valid session.

	Skipped for agent identities (is_agent_identity) - their identity and
	accountability come from the autonomy gate + action log, not a keypad.
	A human asking the copilot or an MCP client needs an open unlock window.
	Off unless the property enables require_cashier_pin.

	Supports a short unlock window via frappe.cache (set by verify_cashier_pin).
	"""
	if not property or not frappe.db.get_value(
			"Property", property, "require_cashier_pin"):
		return
	if is_agent_identity():
		return
	user = frappe.session.user
	lock_minutes = _pin_policy(property)[1]

	# Sliding unlock window (set after a successful PinPad entry)
	cache_key = f"kamra_cashier_unlock:{user}"
	if frappe.cache.get_value(cache_key):
		# refresh sliding window
		frappe.cache.set_value(cache_key, 1, expires_in_sec=lock_minutes * 60)
		return
	if getattr(frappe.flags, "kamra_agent_call", False):
		# a PIN is never typed to an AI; the human unlocks on screen
		frappe.throw("PIN_REQUIRED: " + _("this money action needs your cashier PIN. Unlock with your "
			"PIN on the Kamra screen, then ask again."))
	_check_user_pin(user, pin, property)
	frappe.cache.set_value(cache_key, 1, expires_in_sec=lock_minutes * 60)


# Who may approve what a captain cannot do alone (voiding food the kitchen
# has already started, say): permission "approve" on Folio, so a hotel
# picks its approvers in Role Permission Manager. Defaults: Hotel Admin
# and Finance. The same rule the reason-code supervisor check uses
# (kamra.ledger.require_reason).
APPROVE = ("Folio", "approve")
SUPERVISOR_ROLES = ("Hotel Admin", "Finance", "System Manager", "Administrator")  # the defaults
# At the POS only (void approvals): POS Order "approve_voids". The F&B
# Manager runs the floor too, but never approves folio corrections.
POS_APPROVE = ("POS Order", "approve_voids")
POS_SUPERVISOR_ROLES = SUPERVISOR_ROLES + ("F&B Manager",)  # the defaults
_HUMAN_SUPERVISOR = {"Hotel Admin", "Finance", "System Manager", "F&B Manager"}


# Waiving a cancellation fee is the manager's call (the hotel admin), not the
# desk's: cancel_reservation / cancel_itinerary refuse waive_fee for anyone
# else, and the cancel panel only offers it to them. The night audit's own
# waivers (no_show) are not a person's decision and do not ask.
FEE_WAIVER_ROLES = ADMIN


def can_waive_fee(user: str | None = None) -> bool:
	return bool(set(frappe.get_roles(user)) & set(FEE_WAIVER_ROLES))


def require_fee_waiver(waive_fee) -> None:
	"""Refuse waive_fee from anyone who is not a hotel admin."""
	if cint(waive_fee) and not can_waive_fee():
		from frappe import _
		frappe.throw(_("Only the hotel's manager can waive the cancellation fee."),
		             frappe.PermissionError)


def supervisor_roles(perm=APPROVE) -> list[str]:
	"""Roles that may approve now (Role Permission Manager), Administrator aside."""
	return sorted(perm_roles(*perm) - {"Administrator"})


def is_supervisor(user: str | None = None, perm=APPROVE) -> bool:
	user = user or frappe.session.user
	if user == "Administrator":
		return True
	roles = set(frappe.get_roles(user))
	# hard rule: an AI agent's own identity never approves, whatever a
	# site grants the Kamra Agent role (an agent that is also a human
	# supervisor's account keeps that account's rights, as before)
	if "Kamra Agent" in roles and not roles & _HUMAN_SUPERVISOR:
		return False
	return frappe.has_permission(*perm, user=user, ignore_share_permissions=True)


def supervisors_for(property: str, perm=APPROVE, roles=None) -> list[dict]:
	"""Who can approve on a till at this property: enabled users holding
	`perm` (or one of `roles`, when a property setting names them), with
	access to the property and a cashier PIN set. Names only."""
	if roles is not None:
		users = set(frappe.get_all(
			"Has Role", filters={"role": ["in", [r for r in roles if r != "Administrator"]],
			                     "parenttype": "User"},
			pluck="parent", distinct=True))
	else:
		users = {u for u in frappe.get_all(
			"Has Role", filters={"role": ["in", supervisor_roles(perm) or [""]],
			                     "parenttype": "User"},
			pluck="parent", distinct=True) if is_supervisor(u, perm)}
	users &= set(frappe.get_all("Cashier PIN", pluck="name"))
	out = []
	for u in frappe.get_all("User", filters={"name": ["in", list(users) or [""]],
	                                         "enabled": 1, "user_type": "System User"},
	                        fields=["name", "full_name"], order_by="full_name"):
		allowed = restricted_properties(u.name)
		if allowed is None or property in allowed:
			out.append({"user": u.name, "full_name": u.full_name or u.name})
	return out


def verify_supervisor(property: str, supervisor: str | None, pin,
                      perm=APPROVE) -> str:
	"""A supervisor approves at someone else's till with their user id and
	their own cashier PIN. The PIN is always required here, whatever the
	property's PIN setting, because it is the only proof the supervisor was
	there. Wrong PINs count against the supervisor's lock like any other
	entry. Returns the approving user."""
	supervisor = (supervisor or "").strip()
	if not supervisor or not frappe.db.exists("User", supervisor):
		frappe.throw("SUPERVISOR_REQUIRED: " + _("pick the supervisor who approves this."),
		             frappe.PermissionError)
	if not frappe.db.get_value("User", supervisor, "enabled") or \
			not is_supervisor(supervisor, perm):
		frappe.throw(_("{0} cannot approve this. It needs one of: {1}.").format(
			supervisor, role_names(supervisor_roles(perm))), frappe.PermissionError)
	allowed = restricted_properties(supervisor)
	if property and allowed is not None and property not in allowed:
		frappe.throw(_("{0} has no access to {1}.").format(supervisor, property),
		             frappe.PermissionError)
	if not frappe.db.exists("Cashier PIN", supervisor):
		frappe.throw("PIN_NOT_SET: " + _("{0} has no cashier PIN yet. They set one the first time a "
			"money action asks for it.").format(supervisor))
	if not pin:
		frappe.throw("SUPERVISOR_PIN_REQUIRED: " + _("the supervisor enters their PIN."))
	_check_user_pin(supervisor, pin, property)
	return supervisor


def _pin_fails_key(user: str) -> str:
	# ponytail: the old supervisor-only key name, kept so tests and the eval
	# harness that clear it still reset the one counter every PIN check uses
	return f"kamra_supervisor_pin_fails:{user}"


def _check_user_pin(user: str, pin, property: str | None):
	"""Check `user`'s cashier PIN; wrong tries count towards the lock.

	The wrong-try counter lives in the cache, not on the Cashier PIN record:
	a refused request rolls its own database writes back, so a counter saved
	there never reached the lock."""
	max_attempts, lock_minutes = _pin_policy(property)
	fails_key = _pin_fails_key(user)
	if not frappe.db.exists("Cashier PIN", user):
		frappe.throw("PIN_NOT_SET: " + _("set your cashier PIN first (ask for it on this screen), then retry."))
	doc = frappe.get_doc("Cashier PIN", user)
	if doc.get("must_reset"):
		frappe.throw("PIN_MUST_RESET: " + _("your PIN was reset by an admin - enroll a new PIN first."))
	if _pin_locked(doc) or cint(frappe.cache.get_value(fails_key)) >= max_attempts:
		frappe.throw("PIN_LOCKED: " + _("too many wrong attempts - try again later."))
	if not pin:
		frappe.throw("PIN_REQUIRED: " + _("this action needs your cashier PIN."))
	from frappe.utils.password import get_decrypted_password
	stored = get_decrypted_password("Cashier PIN", user, "pin",
	                                raise_exception=False)
	if not stored or str(pin).strip() != str(stored):
		attempts = cint(frappe.cache.get_value(fails_key)) + 1
		frappe.cache.set_value(fails_key, attempts, expires_in_sec=lock_minutes * 60)
		if attempts >= max_attempts:
			frappe.throw("PIN_LOCKED: " + _("too many wrong attempts - locked for {0} minutes.").format(lock_minutes))
		frappe.throw(_("Wrong cashier PIN."))
	# success
	frappe.cache.delete_value(fails_key)
	if doc.pin_attempts or doc.locked_until:
		doc.pin_attempts = 0
		doc.locked_until = None
		doc.save(ignore_permissions=True)


def unlock_cashier_session(property: str, pin: str) -> dict:
	"""Explicit PinPad verify: validates PIN and opens the unlock window."""
	# Clear any existing unlock so we always re-validate
	frappe.cache.delete_value(f"kamra_cashier_unlock:{frappe.session.user}")
	require_cashier_pin(property, pin)
	return {"ok": True, "unlocked_minutes": _pin_policy(property)[1]}


def cashier_unlock_status(property: str) -> dict:
	required = bool(property and frappe.db.get_value(
		"Property", property, "require_cashier_pin"))
	user = frappe.session.user
	has_pin = bool(frappe.db.exists("Cashier PIN", user))
	must_reset = False
	locked = False
	if has_pin:
		doc = frappe.get_doc("Cashier PIN", user)
		must_reset = bool(doc.get("must_reset"))
		locked = _pin_locked(doc) or cint(frappe.cache.get_value(
			_pin_fails_key(user))) >= _pin_policy(property)[0]
	unlocked = bool(frappe.cache.get_value(f"kamra_cashier_unlock:{user}"))
	return {
		"required": required,
		"has_pin": has_pin,
		"must_reset": must_reset,
		# may approve at someone else's till, so setting a PIN is worth offering
		# even where the property asks no PIN of its own staff
		"approves": any(is_supervisor(user, perm) for perm in (
			APPROVE, POS_APPROVE, ("POS Order", "approve_refunds"))),
		"locked": locked,
		"unlocked": unlocked or not required or user == "Administrator",
		# how long an unlock lasts here (Settings -> Finance, pin_lock_minutes)
		"unlock_minutes": _pin_policy(property)[1] if property else PIN_LOCK_MINUTES,
	}
