"""Staff & access - who can sign in, with which roles, at which properties.

Replaces sending a GM to Frappe Desk's User list. The rules a hotel needs
and Desk doesn't know about:

- Only the Administrator account adds, edits, sets a password for or deletes
  a person (_administrator_only). A Hotel Admin and IT only read the
  list. Upstream let a Hotel Admin do it, inside their own properties and
  roles: those checks went with it.
- Staff never set their own password: no link by email, no reset. The
  Administrator types it here and tells them.
- Deleting closes the account for good and keeps the row: what the person
  charged and did still shows their name. Their email is free again.
- Only Kamra's roles are touched; anything else on the user stays.

Property access is Frappe User Permissions on Property - the same thing
`authz.restricted_properties` enforces on every endpoint.
"""

import json
import re
import unicodedata
from contextlib import contextmanager

import frappe
from frappe import _
from frappe.auth import MAX_PASSWORD_SIZE
from frappe.model.rename_doc import get_link_fields, rename_doc
from frappe.rate_limiter import rate_limit
from frappe.utils import cint, now_datetime, today, validate_email_address
from frappe.utils.password import (
	delete_all_passwords_for,
	delete_login_failed_cache,
	remove_encrypted_password,
	update_password,
)
from frappe.utils.password_strength import test_password_strength

from kamra.authz import IT_ADMIN, require_perm
from kamra.install import AGENT_EMAIL
from kamra.languages import site_language
from kamra.localization import pack_for
from kamra.lost_race import retry_lost_race
from kamra.kamra.doctype.reservation.reservation import lock_property_for_inventory

ROLES = (
	("Hotel Admin", "Hotel Admin",
	 "Runs the property: every app, all settings, staff and access."),
	("Front Desk", "Front Desk",
	 "Bookings, check-in and out, guests, folios and the cashier till."),
	("Revenue Manager", "Revenue",
	 "Rates, seasons, guardrails, channels, the booking engine and banquet sales."),
	("Finance", "Finance",
	 "Billing, ledgers, night audit, exports, tax and cashier controls."),
	("Night Auditor", "Night Auditor",
	 "End of Day: arrivals, departures, cashier closure, room and tax posting, the audit pack."),
	("F&B Manager", "F&B Manager",
	 "Outlets, the menu, waiters and tables, the kitchen display, F&B reports and approving POS voids."),
	("Housekeeping Supervisor", "Housekeeping Supervisor",
	 "The room board, inspections, task deadlines and laundry pricing."),
	("Housekeeping", "Housekeeping",
	 "Their own tasks, room status and lost & found - usually on the phone app."),
	("POS Integrator", "POS integration",
	 "A service account for a third-party POS: finds in-house rooms and posts room charges, nothing else."),
	("System Manager", "IT administrator",
	 "Site administration: developer keys, new properties, every setting."),
	("Owner", "Unit owner",
	 "Their own units only: occupancy, bookings and revenue. Guest contact stays off unless an admin turns it on."),
)
ROLE_NAMES = tuple(r for r, _l, _d in ROLES)
_NOT_CUSTOM = (*ROLE_NAMES, "Administrator", "Guest", "All", "Desk User", "Kamra Agent",
               "MCP Read", "MCP Manage")


def custom_roles() -> list[str]:
	"""The hotel's own roles: any Role created in Desk that Role Permission
	Manager has given a permission on a Kamra doctype."""
	kamra_dts = frappe.get_all("DocType", filters={"module": "Kamra"}, pluck="name")
	roles = set(frappe.get_all("Custom DocPerm", filters={"parent": ("in", kamra_dts)},
	                           pluck="role", distinct=True))
	enabled = set(frappe.get_all("Role", filters={"disabled": 0}, pluck="name"))
	# a role that also carries rights outside Kamra (another app's role, or
	# one IT gave Desk powers) is IT's to hand out, not a Hotel Admin's
	outside = {"parent": ("not in", kamra_dts), "role": ("in", list(roles) or [""])}
	wider = set(frappe.get_all("DocPerm", filters=outside, pluck="role", distinct=True)) | \
		set(frappe.get_all("Custom DocPerm", filters=outside, pluck="role", distinct=True))
	return sorted((roles & enabled) - wider - set(_NOT_CUSTOM))


def role_names() -> tuple:
	"""Built-in roles, then the hotel's own (see custom_roles)."""
	return ROLE_NAMES + tuple(custom_roles())
IT_ONLY = ("System Manager",)
NEVER_LISTED = ("Administrator", "Guest")


MIN_PASSWORD_LENGTH = 10
MIN_PASSWORD_SCORE = 2  # zxcvbn, 0 to 4
# the word itself, which zxcvbn's English lists don't have
WEAK_WORDS = ("contraseña", "contrasena", "senha", "clave", "recepcion", "hotel", "kamra")
DELETED_DOMAIN = "@cuenta-borrada.invalid"  # .invalid never receives mail (RFC 2606)
WRITTEN_ONCE = ("tabVersion", "tabComment", "tabActivity Log", "tabAgent Action Log", "tabNotification Log")


def _administrator_only() -> None:
	"""The one account that manages the others. Not a role: a Hotel Admin or a
	System Manager is refused too."""
	if frappe.session.user != "Administrator":
		frappe.throw(_("Only the administrator can manage accounts."), frappe.PermissionError)


def _service_users() -> set:
	return set(frappe.get_all("Kamra Service Account", pluck="user"))


def _managed(user: str):
	"""The User behind a person on the staff list, or a refusal: never a
	built-in account, the caller's own, an integration's or a deleted one."""
	# its real name: the lookup ignores case. Taken to the end: nobody else changes the account, nor does the person sign
	# in, meanwhile (a session that appeared half way would have the rename commit there)
	name = frappe.db.get_value("User", user, "name", for_update=True) if user else None
	doc = None
	if name and name not in (*NEVER_LISTED, AGENT_EMAIL, frappe.session.user) and name not in _service_users():
		doc = frappe.get_doc("User", name)
	if not doc or doc.kamra_deleted_on or doc.user_type != "System User" \
			or not {r.role for r in doc.roles} & set(role_names()):
		frappe.throw(_("That account can't be managed here."), frappe.PermissionError)
	return doc


def _valid_email(email: str) -> str:
	from kamra.service_accounts import DOMAIN

	email = (email or "").strip().lower()
	one = email and "," not in email and validate_email_address(email) == email  # bare: not a list, no name before
	if len(email) > 140 or email.endswith((DOMAIN, DELETED_DOMAIN)) or not one:
		frappe.throw(_("Enter a valid email address."))
	return email


def _plain(text) -> str:
	"""Lower case, no accents."""
	text = unicodedata.normalize("NFKD", str(text or "").lower())
	return "".join(c for c in text if not unicodedata.combining(c))


def _check_password(new_password: str, property: str, *about) -> None:
	"""Long enough, not a common one, and without the person's name (`about`:
	name and email) or the hotel's. The site's own policy, stricter, is still
	the Administrator's."""
	hotel = frappe.db.get_value("Property", property, "property_name") or property
	person = " ".join(str(a or "").partition("@")[0] for a in about)
	names = set(re.findall(r"[^\W\d_]+", _plain(f"{person} {hotel} {property}"))) - {"hotel"}
	pwd_plain = _plain(new_password)  # «pwd» in the name: an error report hides those
	pwd_words = set(re.findall(r"[^\W\d_]+", pwd_plain))
	# a short name (Ana) only as a word of its own: it is inside many others
	named = any(n in pwd_plain if len(n) > 3 else len(n) == 3 and n in pwd_words for n in names)
	if not MIN_PASSWORD_LENGTH <= len(new_password or "") <= MAX_PASSWORD_SIZE or named or \
			test_password_strength(new_password, user_inputs=[*about, hotel, *WEAK_WORDS])["score"] < MIN_PASSWORD_SCORE:
		frappe.throw(_("Use at least 10 characters, without the person's or the hotel's name. "
		               "Three words in a row will do."))


def _close_sessions(user: str) -> None:
	"""Sign the person out everywhere, in this transaction. Frappe's
	delete_session commits: a failure after it would leave half a change."""
	table = frappe.qb.DocType("Sessions")
	sids = frappe.qb.from_(table).select(table.sid).where(table.user == user).run(pluck=True)
	if sids:
		frappe.db.delete("Sessions", {"user": user})
		frappe.db.after_commit.add(lambda: frappe.cache.hdel("session", sids))


@contextmanager
def _only_where_it_is(old: str, new: str):
	"""Frappe renames the owner of every row table by table, all of them, with everybody waiting. What can go before does:
	the tables where nobody saves a row again are renamed here, and the ones where `old`, looked for taking nothing, is no
	owner are told to Frappe as having none (it would find no row there). Any other goes as always."""
	done = set()
	for table, columns in frappe.db.sql("""select table_name, group_concat(column_name) from information_schema.columns
			where table_schema = database() and column_name in ('owner', 'modified_by') group by table_name"""):
		columns = columns.split(",")
		here = " or ".join(f"exists(select 1 from `{table}` where `{c}` = %(old)s)" for c in columns)
		if frappe.db.sql(f"select {here}", {"old": old})[0][0]:
			if table not in WRITTEN_ONCE:
				continue
			for c in columns:
				frappe.db.sql(f"update `{table}` set `{c}` = %(new)s where `{c}` = %(old)s", {"old": old, "new": new})
		done.add(table)
	usual = frappe.db.get_table_columns_description
	frappe.db.get_table_columns_description = lambda table: [] if table in done else usual(table)
	try:
		yield
	finally:
		frappe.db.get_table_columns_description = usual


def _rename_account(old: str, new: str, property: str) -> None:
	"""Move an account to another email, all or nothing. rename_doc carries
	every link, owner, role, permission and the password; not the till PIN
	(named after the user) nor the user's own defaults and second step."""
	_close_sessions(old)  # first: with none left, the rename below doesn't commit half way
	if frappe.db.exists("Cashier PIN", old):
		if frappe.db.exists("Cashier PIN", new):  # a leftover of an account that is gone
			frappe.delete_doc("Cashier PIN", new, force=True, ignore_permissions=True, delete_permanently=True)
		rename_doc("Cashier PIN", old, new, force=True, ignore_permissions=True, show_alert=False, rebuild_search=False)
	frappe.db.set_value("DefaultValue", {"parent": old}, "parent", new, update_modified=False)
	for key in ("otpsecret", "otplogin"):
		frappe.db.set_value("DefaultValue", {"parent": "__2fa", "defkey": f"{old}_{key}"}, "defkey", f"{new}_{key}",
		                    update_modified=False)
	# from the property's row on, everybody who saves a stay, a bill or a room waits: what can go before it does. The
	# person's notification settings, which the rename would move at its end, emptying the cache once more
	if frappe.db.exists("Notification Settings", old):
		rename_doc("Notification Settings", old, new, force=True, show_alert=False)
	frappe.get_doc("User", old)  # the renames above emptied the cache
	for field in get_link_fields("User"):
		frappe.get_meta(field["parent"])
	with _only_where_it_is(old, new):
		lock_property_for_inventory(property)  # its turn, as theirs: they hold rows this one wants, and the other way round
		rename_doc("User", old, new, force=True, ignore_permissions=True, show_alert=False, rebuild_search=False)
	frappe.clear_cache(user=old)
	frappe.clear_cache(user=new)


def _claim_email(email: str, property: str) -> None:
	"""Make `email` free for an account, or refuse. A deleted account gives it
	up and keeps its history under a name of its own: whoever comes next
	starts clean."""
	name = frappe.db.get_value("User", email, "name", for_update=True)
	if not name:
		return
	if not frappe.db.get_value("User", name, "kamra_deleted_on"):
		frappe.throw(_("There is already an account with that email."), frappe.DuplicateEntryError)
	_rename_account(name, f"baja-{today()}-{frappe.generate_hash(length=8)}{DELETED_DOMAIN}", property)


def _caller_is_it() -> bool:
	return bool(set(IT_ADMIN) & set(frappe.get_roles()))


def _visible_to(user_props: set | None, prop: str) -> bool:
	return user_props is None or prop in user_props


def _user_properties(user: str) -> list | None:
	rows = frappe.get_all("User Permission",
	                      filters={"user": user, "allow": "Property"},
	                      pluck="for_value")
	return sorted(rows) if rows else None


@frappe.whitelist()
@require_perm("Property", "configure")
def staff_roles() -> list:
	"""The roles a person can hold, and whether the caller may hand each out."""
	it = _caller_is_it()
	return [{"role": r, "label": label, "description": desc,
	         "assignable": it or r not in IT_ONLY} for r, label, desc in ROLES] + [
		{"role": r, "label": r, "assignable": True, "custom": True,
		 "description": _("Your own role. What it may do is set in Role Permission Manager.")}
		for r in custom_roles()]


@frappe.whitelist()
@require_perm("Property", "configure")
def list_staff(property: str) -> list:
	"""Everyone with a Kamra role who can reach this property."""
	me = frappe.session.user
	names = role_names()
	hidden = {*NEVER_LISTED, AGENT_EMAIL, *_service_users()}
	holders = frappe.get_all("Has Role",
	                         filters={"role": ("in", names), "parenttype": "User"},
	                         fields=["parent", "role"])
	by_user: dict[str, list] = {}
	for h in holders:
		if h.parent not in hidden:
			by_user.setdefault(h.parent, []).append(h.role)
	if not by_user:
		return []
	users = frappe.get_all(
		"User",
		filters={"name": ("in", list(by_user)), "user_type": "System User",
		         "kamra_deleted_on": ("is", "not set")},
		fields=["name", "full_name", "email", "enabled", "last_login",
		        "last_active", "user_image", "kamra_job_title"],
		order_by="enabled desc, full_name asc")
	perms: dict[str, list] = {}
	for p in frappe.get_all("User Permission",
	                        filters={"user": ("in", list(by_user)), "allow": "Property"},
	                        fields=["user", "for_value"]):
		perms.setdefault(p.user, []).append(p.for_value)
	pins = {p.name: p.must_reset for p in frappe.get_all(
		"Cashier PIN", filters={"name": ("in", list(by_user))}, fields=["name", "must_reset"])}

	out = []
	for u in users:
		props = sorted(perms[u.name]) if u.name in perms else None
		if not _visible_to(set(props) if props is not None else None, property):
			continue
		roles = [r for r in names if r in by_user[u.name]]
		out.append({
			"user": u.name, "full_name": u.full_name or "", "email": u.email or u.name,
			"job_title": u.kamra_job_title or "",
			"enabled": u.enabled, "roles": roles, "properties": props,
			"last_login": str(u.last_login) if u.last_login else None,
			"last_active": str(u.last_active) if u.last_active else None,
			"user_image": u.user_image,
			"pin": ("reset" if pins[u.name] else "set") if u.name in pins else "none",
			"is_self": u.name == me,
			"editable": me == "Administrator" and u.name != me,
		})
	return out


def _parse_list(val) -> list | None:
	if val in (None, "", "all"):
		return None
	if isinstance(val, str):
		val = json.loads(val)
	return [v for v in val if v]


@frappe.whitelist(methods=["POST"])
@require_perm("Property", "configure")
@rate_limit(limit=120, seconds=3600)
@retry_lost_race(its_rows=True)
def save_staff(property: str, email: str, full_name: str, roles, properties=None,
               enabled=1, job_title=None, new_password: str | None = None) -> dict:
	"""Add a person, with `new_password`, or change an existing person's name,
	job title, roles, property access and whether they can sign in."""
	_administrator_only()
	email = _valid_email(email)
	full_name = (full_name or "").strip()
	if not full_name:
		frappe.throw(_("Enter their name."))

	want_roles = _parse_list(roles) or []
	kamra_roles = role_names()
	unknown = [r for r in want_roles if r not in kamra_roles]
	if unknown:
		frappe.throw(_("Unknown role: {0}").format(", ".join(unknown)))
	if not want_roles:
		frappe.throw(_("Pick at least one role."))
	want_props = _parse_list(properties)
	on = str(enabled).lower() in ("1", "true")

	for p in want_props or []:
		if not frappe.db.exists("Property", p):
			frappe.throw(_("Unknown property: {0}").format(p))

	exists = not new_password and frappe.db.exists("User", email)
	before = {}
	if exists:
		user = _managed(email)
		held = {r.role for r in user.roles}
		before = {"full_name": user.full_name, "job_title": user.kamra_job_title or "",
		          "roles": [r for r in kamra_roles if r in held],
		          "properties": _user_properties(email), "enabled": user.enabled}
	else:
		new_password = (new_password or "").strip()  # a phone keyboard leaves a space behind
		_check_password(new_password, property, full_name, email)
		_claim_email(email, property)
		user = frappe.get_doc({
			"doctype": "User", "email": email, "first_name": full_name,
			"user_type": "System User", "send_welcome_email": 0, "enabled": 1,
			"last_password_reset_date": today(),
			# the desk's, where the country pack says which; else the site's
			"language": getattr(pack_for(property), "DESK_LANGUAGE", None) or site_language(),
		})

	# --- write ----------------------------------------------------------------
	names = full_name.split(" ", 1)
	user.first_name = names[0]
	user.last_name = names[1] if len(names) > 1 else ""
	user.enabled = 1 if on else 0
	if job_title is not None:
		user.kamra_job_title = str(job_title).strip()[:140]
	keep = [r for r in user.roles if r.role not in kamra_roles]
	user.set("roles", [])
	for r in keep:
		user.append("roles", {"role": r.role})
	for r in want_roles:
		user.append("roles", {"role": r})
	user.flags.ignore_permissions = True
	if exists:
		user.save()
	else:
		user.insert()
		update_password(user.name, new_password)  # hashed, in this same transaction

	existing = frappe.get_all("User Permission",
	                          filters={"user": email, "allow": "Property"},
	                          fields=["name", "for_value"])
	target = set(want_props or [])
	for row in existing:
		if want_props is None or row.for_value not in target:
			frappe.delete_doc("User Permission", row.name, ignore_permissions=True, force=True)
	have = {row.for_value for row in existing}
	for p in sorted(target - have):
		frappe.get_doc({"doctype": "User Permission", "user": email, "allow": "Property",
		                "for_value": p, "apply_to_all_doctypes": 1}).insert(ignore_permissions=True)

	after = {"full_name": user.full_name, "job_title": user.kamra_job_title or "",
	         "roles": want_roles, "properties": want_props, "enabled": user.enabled}
	from kamra.savings import log_action
	log_action("staff_added" if not exists else "staff_changed", "User", email,
	           property=property,
	           rationale=f"{'Added' if not exists else 'Changed access for'} {full_name} <{email}>",
	           before_snapshot=before if exists else None, after_snapshot=after)
	return {"ok": True, "user": email, "created": not exists}


@frappe.whitelist(methods=["POST"])
@require_perm("Property", "configure")
@rate_limit(limit=60, seconds=3600)
@retry_lost_race
def set_staff_password(property: str, user: str, new_password: str) -> dict:
	"""Give a person a new password and sign them out everywhere. It is stored
	hashed and never written to the log, an error or the reply."""
	_administrator_only()
	doc = _managed(user)
	new_password = (new_password or "").strip()  # a phone keyboard leaves a space behind
	_check_password(new_password, property, doc.full_name, doc.name)
	# what signs in without the password: it would outlive the change
	frappe.db.delete("OAuth Bearer Token", {"user": doc.name})
	frappe.db.set_value("MCP OAuth Grant", {"user": doc.name, "revoked": 0}, "revoked", 1)
	frappe.db.set_value("User", doc.name, {"api_key": None, "reset_password_key": "", "last_password_reset_date": today()})
	remove_encrypted_password("User", doc.name, "api_secret")
	from kamra.savings import log_action
	log_action("staff_password_set", "User", doc.name, property=property,
	           rationale=f"Set a new password for {doc.full_name} <{doc.name}>")
	delete_login_failed_cache(doc.name)
	# last: closing the sessions commits what is written so far
	update_password(doc.name, new_password, logout_all_sessions=True)
	return {"ok": True}


@frappe.whitelist(methods=["POST"])
@require_perm("Property", "configure")
@rate_limit(limit=60, seconds=3600)
@retry_lost_race(its_rows=True)
def change_staff_email(property: str, user: str, new_email: str) -> dict:
	"""Move a person to another email, the one they sign in with. Password,
	till PIN, roles, tasks and history go with them."""
	_administrator_only()
	doc = _managed(user)
	old, new = doc.name, _valid_email(new_email)
	if new == old:
		return {"ok": True, "user": old}
	_claim_email(new, property)
	_rename_account(old, new, property)
	from kamra.savings import log_action
	log_action("staff_email_changed", "User", new, property=property,
	           rationale=f"Changed the email of {doc.full_name}: {old} to {new}",
	           before_snapshot={"email": old}, after_snapshot={"email": new})
	return {"ok": True, "user": new}


@frappe.whitelist(methods=["POST"])
@require_perm("Property", "configure")
@rate_limit(limit=60, seconds=3600)
@retry_lost_race
def delete_staff(property: str, user: str) -> dict:
	"""Close a person's account for good. The row stays, off the list, so what
	they charged and did keeps their name; work not started is unassigned."""
	_administrator_only()
	doc = _managed(user)
	name, full_name = doc.name, doc.full_name
	if frappe.db.exists("Cashier Session", {"user": name, "status": "Open"}):
		frappe.throw(_("{name} has an open cashier session. Close it before deleting the account.").format(
			name=full_name))
	frappe.db.set_value("User", name, {
		"enabled": 0, "kamra_deleted_on": now_datetime(), "api_key": None, "reset_password_key": ""})
	delete_all_passwords_for("User", name)  # the password and the API secret
	if frappe.db.exists("Cashier PIN", name):
		frappe.delete_doc("Cashier PIN", name, force=True, ignore_permissions=True, delete_permanently=True)
	frappe.db.delete("OAuth Bearer Token", {"user": name})
	frappe.db.set_value("MCP OAuth Grant", {"user": name, "revoked": 0}, "revoked", 1)

	unassigned = 0
	for doctype, statuses, clear in (
		("Housekeeping Task", ("Pending", "In Progress"),
		 {"assigned_to_user": None, "assignment_status": "Unassigned"}),
		("Service Ticket", ("Open", "In Progress"), {"assigned_to_user": None}),
	):
		mine = {"assigned_to_user": name, "status": ("in", statuses)}
		unassigned += frappe.db.count(doctype, mine)
		frappe.db.set_value(doctype, mine, clear)

	from frappe.desk.doctype.notification_settings.notification_settings import toggle_notifications
	toggle_notifications(name, enable=False, ignore_permissions=True)
	from kamra.savings import log_action
	log_action("staff_deleted", "User", name, property=property,
	           rationale=f"Deleted the account of {full_name} <{name}>",
	           before_snapshot={"enabled": cint(doc.enabled), "roles": [r.role for r in doc.roles]},
	           after_snapshot={"unassigned": unassigned})
	_close_sessions(name)
	frappe.clear_cache(user=name)
	frappe.cache.delete_value(["enabled_users", "users_for_mentions"])
	return {"ok": True, "unassigned": unassigned}


@frappe.whitelist()
@require_perm("Property", "configure")
def role_matrix() -> dict:
	"""Per role, the settings pages it may change (admins: all of them)."""
	from kamra.authz import ADMIN
	from kamra.settings import MODULES
	out = {}
	for r in ROLE_NAMES:
		out[r] = [m.id for m in MODULES if r in ADMIN or r in m.editors]
	return out
