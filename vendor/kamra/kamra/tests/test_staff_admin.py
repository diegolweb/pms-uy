"""Staff & access: only the Administrator account manages the others (kamra.staff).

Who may call it, and what each change leaves behind: the password (hashed, sessions
closed, never logged), the email (everything moves with it, till PIN included) and the
deletion (nobody signs in again, their name stays on what they did).
"""

from __future__ import annotations

import json
from unittest.mock import patch

import frappe
from frappe.auth import validate_api_key_secret
from frappe.tests import IntegrationTestCase
from frappe.utils.password import check_password, get_decrypted_password

from kamra import mcp_access, owners, staff
from kamra.install import AGENT_EMAIL, ensure_agent_identity
from kamra.tests.audit_fixtures import PROP_A, TODAY, AuditTestCase, ensure_user, make_property
from kamra.tests.test_savings_lost_transaction import _second_connection

ANA = "ut.staff.ana@example.com"
NEW = "ut.staff.ana.nueva@example.com"
OLD_PWD = "mesa verde lluvia"
NEW_PWD = "tres barcos lentos"


class StaffAdminTest(AuditTestCase):
	properties = (PROP_A,)

	def setUp(self):
		self.enterContext(patch.object(frappe.local, "request_ip", "127.0.0.1", create=True))  # the log of a closed session asks for it
		super().setUp()
		make_property(PROP_A, business_date=TODAY)
		self.add(ANA, "Ana Pereyra")

	def as_user(self, user):
		frappe.set_user(user)  # nosemgrep: frappe-setuser -- who makes the call under test

	def add(self, email, name, pwd=OLD_PWD, roles=("Front Desk",)):
		return staff.save_staff(PROP_A, email, name, json.dumps(roles), job_title="Recepcionista", new_password=pwd)

	def session(self, user):
		frappe.db.sql("INSERT INTO `tabSessions` (user, sid, sessiondata, lastupdate) VALUES (%s, %s, '{}', NOW())",
		              (user, frappe.generate_hash()))

	def sessions(self, user):
		return frappe.db.sql("SELECT COUNT(*) FROM `tabSessions` WHERE user = %s", user)[0][0]

	def listed(self):
		return {r["user"]: r for r in staff.list_staff(PROP_A)}

	def pin(self, user, pin="4821"):
		frappe.get_doc({"doctype": "Cashier PIN", "user": user, "pin": pin}).insert(ignore_permissions=True)

	def till(self, user, status="Open"):
		"""A till turn, by hand: opening one for real needs a counter and a float."""
		doc = frappe.new_doc("Cashier Session")
		doc.update({"property": PROP_A, "user": user, "status": status})
		doc.name = f"UT-{frappe.generate_hash(length=8)}"
		doc.db_insert()
		return doc.name

	def everywhere(self, secret):
		"""Tables where the text shows up, of those a change writes to."""
		out = []
		for table in ("Agent Action Log", "Version", "Error Log", "Comment", "Activity Log", "User", "Notification Log",
		              "Deleted Document"):
			for row in frappe.db.sql(f"SELECT * FROM `tab{table}` ORDER BY creation DESC LIMIT 60", as_dict=True):
				if secret in json.dumps(row, default=str, ensure_ascii=False):
					out.append(table)
		return out

	# --- who --------------------------------------------------------------------

	def test_nobody_but_the_administrator(self):
		calls = (
			lambda: self.add("ut.staff.x@example.com", "Equis"),
			lambda: staff.save_staff(PROP_A, ANA, "Ana Pereyra", '["Finance"]'),
			lambda: staff.set_staff_password(PROP_A, ANA, NEW_PWD),
			lambda: staff.change_staff_email(PROP_A, ANA, NEW),
			lambda: staff.delete_staff(PROP_A, ANA),
		)
		for role in ("Front Desk", "Hotel Admin", "System Manager"):
			self.as_user(ensure_user(f"ut.staff.{frappe.scrub(role)}@example.com", [role]))
			for i, call in enumerate(calls):
				with self.subTest(role=role, call=i), self.assertRaises(frappe.PermissionError):
					call()
			self.as_user("Administrator")
		self.as_user("ut.staff.hotel_admin@example.com")  # reads the list, edits no one
		self.assertFalse(any(r["editable"] for r in staff.list_staff(PROP_A)))
		with self.assertRaises(frappe.PermissionError):
			mcp_access.set_mcp_level(PROP_A, ANA, "manage")
		self.as_user("Administrator")
		check_password(ANA, OLD_PWD)
		self.assertEqual(self.listed()[ANA]["roles"], ["Front Desk"])
		self.assertTrue(self.listed()[ANA]["editable"])

	def test_accounts_it_never_touches(self):
		ensure_agent_identity()
		service = f"svc-ut{frappe.generate_hash(length=6)}@service.kamra.local"
		ensure_user(service, ["Front Desk"])
		frappe.get_doc({"doctype": "Kamra Service Account", "account_name": "UT", "user": service, "enabled": 1,
		                "scopes": "[]", "properties": "[]"}).insert(ignore_permissions=True)
		self.assertNotIn(service, self.listed())
		for user in ("Administrator", "administrator", "Guest", AGENT_EMAIL, service, "nadie@example.com", ""):
			for call in (lambda u: staff.set_staff_password(PROP_A, u, NEW_PWD),
			             lambda u: staff.change_staff_email(PROP_A, u, NEW),
			             lambda u: staff.delete_staff(PROP_A, u)):
				with self.subTest(user), self.assertRaises(frappe.PermissionError):
					call(user)
		for user in (AGENT_EMAIL, service):
			with self.subTest(user), self.assertRaises((frappe.PermissionError, frappe.ValidationError)):
				staff.save_staff(PROP_A, user, "Otro", '["Front Desk"]')

	# --- password ---------------------------------------------------------------

	def test_password(self):
		self.session(ANA)
		frappe.db.set_value("User", ANA, "reset_password_key", "x" * 64)
		self.assertEqual(staff.set_staff_password(PROP_A, ANA, NEW_PWD), {"ok": True})
		check_password(ANA, NEW_PWD)
		with self.assertRaises(frappe.AuthenticationError):
			check_password(ANA, OLD_PWD)
		self.assertEqual(self.sessions(ANA), 0)
		self.assertFalse(frappe.db.get_value("User", ANA, "reset_password_key"))
		self.assertTrue(frappe.db.exists("Agent Action Log", {"action_type": "staff_password_set", "reference_name": ANA}))
		self.assertEqual([self.everywhere(p) for p in (OLD_PWD, NEW_PWD)], [[], []])

	def test_password_rules(self):
		hotel = frappe.db.get_value("Property", PROP_A, "property_name").split()[-2].lower()  # «Audit»
		for bad in ("", "corta 12", "1234567890", "aaaaaaaaaaaa", "pereyra mesa verde", "la PEREYRÁ de lluvia", "ana mesa verde",
		            f"mesa {hotel} lluvia", "contraseña", "x" * 600):
			with self.subTest(bad[:20]), self.assertRaises(frappe.ValidationError):
				staff.set_staff_password(PROP_A, ANA, bad)
			with self.subTest(bad[:20]), self.assertRaises(frappe.ValidationError):
				self.add("ut.staff.otra@example.com", "Ana Pereyra", bad)
		self.assertFalse(frappe.db.exists("User", "ut.staff.otra@example.com"))
		check_password(ANA, OLD_PWD)
		staff.set_staff_password(PROP_A, ANA, "ventana azul lenta")  # «ana» inside a word is not her name

	def test_adding_with_a_live_email_changes_nothing(self):
		with self.assertRaises(frappe.DuplicateEntryError):
			self.add(ANA, "Otra Persona", NEW_PWD, ["Finance"])
		self.assertEqual(self.listed()[ANA]["full_name"], "Ana Pereyra")
		check_password(ANA, OLD_PWD)
		with self.assertRaises(frappe.ValidationError):  # an old screen, without the password box
			staff.save_staff(PROP_A, "ut.staff.vieja@example.com", "Sin Clave", '["Front Desk"]')
		self.assertFalse(frappe.db.exists("User", "ut.staff.vieja@example.com"))

	# --- email ------------------------------------------------------------------

	def test_email(self):
		self.pin(ANA)
		self.session(ANA)
		turn = self.till(ANA, "Closed")
		task = frappe.get_doc({"doctype": "ToDo", "description": "x", "allocated_to": ANA}).insert(ignore_permissions=True)
		frappe.db.set_value("ToDo", task.name, "owner", ANA)
		out = staff.change_staff_email(PROP_A, ANA, f" {NEW.upper()} ")
		self.assertEqual(out, {"ok": True, "user": NEW})
		self.assertFalse(frappe.db.exists("User", ANA))
		check_password(NEW, OLD_PWD)
		self.assertEqual(self.sessions(ANA) + self.sessions(NEW), 0)
		row = self.listed()[NEW]
		self.assertEqual((row["email"], row["roles"], row["pin"], row["job_title"]),
		                 (NEW, ["Front Desk"], "set", "Recepcionista"))
		self.assertEqual(frappe.db.get_value("Cashier PIN", NEW, "user"), NEW)
		self.assertEqual(get_decrypted_password("Cashier PIN", NEW, "pin"), "4821")
		self.assertEqual(frappe.db.get_value("Cashier Session", turn, "user"), NEW)
		self.assertEqual(frappe.db.get_value("ToDo", task.name, ["owner", "allocated_to"]), (NEW, NEW))
		log = frappe.get_last_doc("Agent Action Log", {"action_type": "staff_email_changed"})
		self.assertEqual((log.reference_name, json.loads(log.before_snapshot)), (NEW, {"email": ANA}))

	def test_email_refused(self):
		self.add(NEW, "Bruno Silva")
		with self.assertRaises(frappe.DuplicateEntryError):
			staff.change_staff_email(PROP_A, ANA, NEW)
		for bad in ("", "sin-arroba", "x@service.kamra.local", "x@cuenta-borrada.invalid"):
			with self.subTest(bad), self.assertRaises(frappe.ValidationError):
				staff.change_staff_email(PROP_A, ANA, bad)
		self.assertEqual({ANA, NEW} - set(self.listed()), set())

	# --- deletion ---------------------------------------------------------------

	def test_deletion(self):
		self.pin(ANA)
		self.session(ANA)
		self.till(ANA, "Closed")
		user = frappe.get_doc("User", ANA)
		user.update({"api_key": "utkey", "api_secret": "utsecret"})
		user.save(ignore_permissions=True)
		log = frappe.get_doc({"doctype": "Agent Action Log", "action_type": "ut", "actor": ANA}).insert(ignore_permissions=True)
		ticket = frappe.get_doc({"doctype": "Service Ticket", "property": PROP_A, "category": "Other", "status": "Open",
		                         "description": "x", "assigned_to_user": ANA})
		ticket.insert(ignore_permissions=True, ignore_mandatory=True)
		self.assertEqual(staff.delete_staff(PROP_A, ANA), {"ok": True, "unassigned": 1})
		with self.assertRaises(frappe.AuthenticationError):
			check_password(ANA, OLD_PWD)
		with self.assertRaises(frappe.AuthenticationError):
			validate_api_key_secret("utkey", "utsecret")
		self.assertEqual(self.sessions(ANA), 0)
		self.assertNotIn(ANA, self.listed())
		self.assertFalse(frappe.db.exists("Cashier PIN", ANA))
		self.assertFalse(frappe.db.get_value("Service Ticket", ticket.name, "assigned_to_user"))
		self.assertEqual(frappe.db.get_value("User", frappe.db.get_value("Agent Action Log", log.name, "actor"),
		                                     ["full_name", "enabled"]), ("Ana Pereyra", 0))
		for call in (lambda: staff.set_staff_password(PROP_A, ANA, NEW_PWD),
		             lambda: staff.save_staff(PROP_A, ANA, "Ana Pereyra", '["Front Desk"]'),
		             lambda: owners._ensure_login(ANA, "Ana")):
			with self.assertRaises((frappe.PermissionError, frappe.ValidationError)):
				call()

		# someone else with her email starts clean; her history keeps her name
		self.add(ANA, "Carla Duarte", NEW_PWD)
		row = self.listed()[ANA]
		self.assertEqual((row["full_name"], row["pin"]), ("Carla Duarte", "none"))
		self.assertFalse(frappe.db.exists("Cashier Session", {"user": ANA}))
		was = frappe.db.get_value("Agent Action Log", log.name, "actor")
		self.assertTrue(was.endswith(staff.DELETED_DOMAIN), was)
		self.assertEqual(frappe.db.get_value("User", was, "full_name"), "Ana Pereyra")

	def test_an_open_till_stops_the_deletion(self):
		self.till(ANA)
		with self.assertRaises(frappe.ValidationError):
			staff.delete_staff(PROP_A, ANA)
		check_password(ANA, OLD_PWD)
		self.assertIn(ANA, self.listed())


class StaffEmailWhileOthersSaveTest(IntegrationTestCase):
	"""With a second connection, as another request: so the person is saved for real, and taken away at the end."""

	def test_neither_waits_for_the_other(self):
		other = _second_connection()
		self.addCleanup(other.close)
		self.addCleanup(setattr, frappe.local, "form_dict", frappe.local.form_dict)
		self.addCleanup(setattr, frappe.local, "request", getattr(frappe.local, "request", None))
		who = "ut.staff.mientras@example.com"
		theirs, hers = f"UT-{frappe.generate_hash(length=8)}", f"UT-{frappe.generate_hash(length=8)}"
		wait = frappe.db.sql("select @@innodb_lock_wait_timeout")[0][0]

		def clean():
			other.rollback()
			frappe.db.rollback()
			frappe.db.sql("set session innodb_lock_wait_timeout = %s", (wait,))
			frappe.db.delete("ToDo", {"name": ("in", (theirs, hers))})
			frappe.db.delete("Has Role", {"parent": who})
			frappe.db.delete("User", {"name": who})
			frappe.db.commit()

		self.addCleanup(clean)
		clean()
		user = frappe.get_doc({"doctype": "User", "name": who, "email": who, "first_name": "Ana", "enabled": 1,
		                       "user_type": "System User", "roles": [{"role": "Front Desk"}]})
		user.db_insert()
		user.roles[0].update({"name": frappe.generate_hash(length=10), "parent": who})
		user.roles[0].db_insert()
		for name, owner in ((theirs, "Administrator"), (hers, who)):
			todo = frappe.get_doc({"doctype": "ToDo", "name": name, "description": "x", "owner": owner})
			todo.db_insert()
			frappe.db.set_value("ToDo", name, "owner", owner, update_modified=False)
		frappe.db.commit()

		cmd = "kamra.staff.change_staff_email"
		frappe.local.request = frappe._dict(path=f"/api/method/{cmd}")
		frappe.local.form_dict = frappe._dict(cmd=cmd)
		self.enterContext(patch.object(frappe.local, "request_ip", "127.0.0.1", create=True))
		for db in (frappe.db, other):
			db.sql("set session innodb_lock_wait_timeout = 1")
		usual = staff._close_sessions

		def save(name):
			other.sql("UPDATE `tabToDo` SET `description` = %s WHERE `name` = %s", (frappe.generate_hash(), name))
			other.commit()

		def meanwhile(user):
			save(theirs)  # in every go, somebody else saves a row of their own once this one has begun
			usual(user)

		with patch.object(staff, "_close_sessions", meanwhile):
			self.assertTrue(staff.change_staff_email(None, who, NEW)["ok"])
		self.assertEqual(frappe.db.get_value("ToDo", hers, "owner"), NEW)
		save(theirs)  # and again, with the change not saved yet
		with self.assertRaises(frappe.QueryTimeoutError):
			save(hers)  # a row that changes does wait
		other.rollback()
		# the next transaction is as always; and nothing is left half way
		frappe.db.rollback()
		self.assertEqual(frappe.db.sql("select @@session.transaction_isolation")[0][0], "REPEATABLE-READ")
		self.assertEqual((frappe.db.exists("User", who), frappe.db.exists("User", NEW)), (who, None))
		self.assertEqual(frappe.db.get_value("ToDo", hers, "owner"), who)
