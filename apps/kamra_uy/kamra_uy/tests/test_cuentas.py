"""D-HR-200 (kamra_uy/cuentas.py): cada puerta por la que un empleado, o alguien sin entrar, podía poner una contraseña o
tocar una cuenta. Cada una por la función que ejecuta Frappe para esa dirección; al final, la contraseña de antes sigue
valiendo. `Administrator` sí cambia la suya, y lo que Kamra guarda por dentro sigue igual."""

import json
from types import SimpleNamespace
from unittest.mock import patch

import frappe
from frappe.core.doctype.user.user import User
from frappe.model.rename_doc import rename_doc
from frappe.tests import IntegrationTestCase
from frappe.utils.password import check_password, update_password
from frappe.website.doctype.web_form.web_form import accept
from werkzeug.test import EnvironBuilder

from kamra_uy import cuentas, puerta

USER = "frappe.core.doctype.user.user."
EMP = "ut.cuentas.empleada@example.com"
OTRO = "ut.cuentas.otro@example.com"
OLD, NEW = "mesa verde lluvia", "Tres barcos lentos 58!"


class Cuentas(IntegrationTestCase):
	def setUp(self):
		frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- quien prepara la prueba
		self.form = frappe.local.form_dict
		# cerrar sesiones hace commit (frappe.sessions.delete_session): la contraseña de prueba de Administrator quedaba puesta
		commit = patch.object(frappe.local.db, "commit", lambda *a, **k: None)
		commit.start()
		self.addCleanup(commit.stop)
		for email in (EMP, OTRO):
			if not frappe.db.exists("User", email):
				frappe.get_doc({"doctype": "User", "email": email, "first_name": "Empleada", "user_type": "System User",
				                "send_welcome_email": 0, "roles": [{"role": "Front Desk"}]}).insert()
			update_password(email, OLD)
		self.key = frappe.get_doc("User", EMP)._reset_password().split("key=")[1]  # un enlace mandado antes

	def tearDown(self):
		frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- vuelta al usuario de las pruebas
		frappe.local.form_dict = self.form
		frappe.db.rollback()

	def call(self, cmd, who=EMP, http="POST", api="v1", /, **form):
		"""La función `cmd` como la ejecuta /api/method (v1) o /api/v2/method, con el cuerpo `form`."""
		from frappe.api.v2 import handle_rpc_call
		from frappe.handler import execute_cmd
		request = EnvironBuilder(method=http, path=f"/api/method/{cmd}", base_url="https://hotel.example.test").get_request()
		with (patch.object(frappe.local, "request", request, create=True),
		      patch.object(frappe.local, "login_manager", SimpleNamespace(user=who, check_password=check_password), create=True)):
			frappe.set_user(who)  # nosemgrep: frappe-setuser -- quien llama a la puerta
			frappe.local.form_dict = frappe._dict(form)
			try:
				return execute_cmd(cmd) if api == "v1" else handle_rpc_call(cmd)
			finally:
				frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- vuelta al usuario de las pruebas

	def intact(self):
		for email in (EMP, OTRO):
			check_password(email, OLD)
			self.assertEqual(frappe.db.get_value("User", email, ["first_name", "enabled", "username"])[:2], ("Empleada", 1))
		self.assertEqual({r.role for r in frappe.get_doc("User", EMP).roles}, {"Front Desk"})

	def test_los_ganchos_estan_puestos(self):
		hooks = frappe.get_hooks("doc_events", app_name="kamra_uy")["User"]
		for event in ("before_validate", "before_rename", "on_trash"):
			self.assertIn("kamra_uy.cuentas.guard_user", hooks[event])

	def test_ninguna_puerta_cambia_una_cuenta(self):
		doc = lambda **kw: {"doctype": "User", "name": EMP, "flags": {"ignore_permissions": 1}, **kw}  # noqa: E731
		as_saved = frappe.get_doc("User", EMP).as_dict(convert_dates_to_str=True)
		doors = [
			(USER + "reset_password", {"user": EMP}),
			(USER + "update_password", {"new_password": NEW, "key": self.key}),
			(USER + "update_password", {"new_password": NEW, "old_password": OLD}),
			(USER + "update_password", {"new_password": NEW}),
			(USER + "change_password", {"user": EMP, "new_password": NEW}),
			(USER + "change_password", {"user": OTRO, "new_password": NEW}),
			(USER + "generate_keys", {"user": EMP}),
			(USER + "impersonate", {"user": OTRO, "reason": "x"}),
			("frappe.client.set_value", {"doctype": "User", "name": EMP, "fieldname": "new_password", "value": NEW}),
			("frappe.client.set_value", {"doctype": "User", "name": EMP, "fieldname": {"first_name": "Otra"}}),
			("frappe.client.set_value", {"doctype": "User", "name": EMP, "fieldname": "language", "value": "en"}),
			("frappe.client.save", {"doc": json.dumps({**as_saved, **doc(new_password=NEW)})}),
			("frappe.client.insert", {"doc": json.dumps({"doctype": "User", "email": "ut.cuentas.x@example.com",
			                                             "first_name": "X", "flags": {"ignore_permissions": 1}})}),
			("frappe.client.insert", {"doc": json.dumps({"doctype": "Has Role", "role": "System Manager", "parent": EMP,
			                                             "parenttype": "User", "parentfield": "roles"})}),
			("frappe.client.delete", {"doctype": "User", "name": OTRO}),
			("frappe.client.delete", {"doctype": "User", "name": EMP}),
			("frappe.client.rename_doc", {"doctype": "User", "old_name": EMP, "new_name": "ut.cuentas.y@example.com"}),
			("frappe.model.rename_doc.update_document_title", {"doctype": "User", "docname": EMP, "name": "ut.cuentas.y@example.com"}),
			("frappe.desk.form.save.savedocs", {"doc": json.dumps({**as_saved, **doc(new_password=NEW)}), "action": "Save"}),
			("frappe.core.api.user_invitation.invite_by_email", {"emails": "z@example.com", "roles": ["System Manager"],
			                                                     "redirect_to_path": "/"}),
			# otra función de Frappe que ejecuta la que se le nombra
			("frappe.desk.treeview.get_all_nodes", {"doctype": NEW, "label": "x", "parent": "0", "key": self.key,
			                                        "tree_method": USER + "update_password"}),
			("frappe.desk.treeview.get_all_nodes", {"doctype": NEW, "label": "x", "parent": "0", "old_password": OLD,
			                                        "tree_method": USER + "update_password"}),
			("frappe.desk.treeview.get_all_nodes", {"doctype": EMP, "label": "x", "parent": NEW,
			                                        "tree_method": USER + "change_password"}),
			("frappe.model.mapper.make_mapped_doc", {"method": USER + "reset_password", "source_name": EMP}),
		]
		for cmd, form in doors:
			for user in (EMP, "Guest"):
				for api in ("v1", "v2"):
					with self.subTest(cmd=cmd, user=user, api=api, form=list(form)):
						with self.assertRaises((frappe.PermissionError, frappe.AuthenticationError)):
							self.call(cmd, user, "POST", api, **form)
						self.intact()

	def test_la_api_de_documentos(self):
		"""/api/resource/User y /api/v2/document/User: por las funciones que ejecuta cada dirección."""
		from frappe.api import v1, v2
		request = EnvironBuilder(method="PUT", path="/api/resource/User", base_url="https://hotel.example.test").get_request()
		body = {"new_password": NEW, "flags": {"ignore_permissions": 1}}
		for form in (body, {"first_name": "Otra", "flags": {"ignore_permissions": 1}}, {"enabled": 0}):
			for write in (lambda: v1.update_doc("User", EMP), lambda: v2.update_doc("User", EMP),
			              lambda: v1.delete_doc("User", EMP), lambda: v2.delete_doc("User", EMP)):
				for user in (EMP, "Guest"):
					with patch.object(frappe.local, "request", request, create=True):
						frappe.set_user(user)  # nosemgrep: frappe-setuser -- quien llama a la puerta
						frappe.local.form_dict = frappe._dict(form)
						with self.subTest(user=user, form=list(form)), self.assertRaises(frappe.PermissionError):
							write()
						frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- vuelta
					self.intact()

	def test_el_formulario_web_de_perfil(self):
		"""/update-profile guarda con ignore_permissions: ni el nombre ni el teléfono."""
		self.assertTrue(frappe.db.get_value("Web Form", {"route": "update-profile"}, "published"))
		request = EnvironBuilder(method="POST", path="/", base_url="https://hotel.example.test").get_request()
		for change in ({"first_name": "Otra"}, {"mobile_no": "+59899123456"}, {"new_password": NEW}):
			frappe.set_user(EMP)  # nosemgrep: frappe-setuser -- quien llama a la puerta
			with (patch.object(frappe.local, "request", request, create=True),
			      patch.object(frappe.local, "request_ip", "127.0.0.75", create=True), self.subTest(change)):
				try:
					accept("edit-profile", json.dumps({"doctype": "User", "name": EMP, "first_name": "Empleada", **change}))
				except frappe.PermissionError:
					pass
				else:
					self.assertIn("new_password", change)  # el formulario no tiene ese campo: no lo lee
			frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- vuelta al usuario de las pruebas
			self.intact()
			self.assertFalse(frappe.db.get_value("User", EMP, "mobile_no"))

	def test_el_alta_por_la_web_y_la_invitacion(self):
		disabled = "frappe.core.doctype.user.user.is_signup_disabled"
		with patch(disabled, return_value=True), self.assertRaises(frappe.ValidationError):
			self.call(USER + "sign_up", "Guest", email="ut.cuentas.s@example.com", full_name="S", redirect_to="")
		# y encendida tampoco: lleva contraseña
		with patch(disabled, return_value=False), self.assertRaises(frappe.PermissionError):
			self.call(USER + "sign_up", "Guest", email="ut.cuentas.s@example.com", full_name="S", redirect_to="")
		self.assertFalse(frappe.db.exists("User", "ut.cuentas.s@example.com"))

		invited = "ut.cuentas.invitada@example.com"
		doc = frappe.get_doc({"doctype": "User Invitation", "email": invited, "app_name": "frappe", "redirect_to_path": "/",
		                      "roles": [{"role": "Front Desk"}]})
		with patch.object(frappe, "sendmail"):
			doc.insert(ignore_permissions=True)
			key = doc.send_invitation_mail()
		self.call("frappe.core.api.user_invitation.accept_invitation", "Guest", "GET", key=key)
		link = frappe.local.response.pop("location")
		frappe.local.response.pop("type")
		self.assertIn("update-password?key=", link)
		with self.assertRaises(frappe.PermissionError):
			self.call(USER + "update_password", "Guest", new_password=NEW, key=link.split("key=")[1].split("&")[0])
		with self.assertRaises(frappe.AuthenticationError):
			check_password(invited, NEW)

	def test_la_pagina_de_entrada_de_frappe_no_pide_el_enlace(self):
		self.assertNotIn(USER + "reset_password", puerta.PAGE_COMMANDS)

	def test_el_oauth_de_frappe_no_da_permisos(self):
		"""Un permiso suyo sigue valiendo tras cambiar la contraseña: no se guarda ninguno, tampoco con Administrator."""
		for who in ("Guest", EMP, "Administrator"):
			frappe.set_user(who)  # nosemgrep: frappe-setuser -- quien llama
			for doctype, key in (("OAuth Client", "app_name"), ("OAuth Authorization Code", "authorization_code"),
			                     ("OAuth Bearer Token", "access_token")):
				with self.subTest(f"{doctype} · {who}"), self.assertRaises(frappe.PermissionError):
					frappe.get_doc({"doctype": doctype, key: "ut-cuentas"}).insert(ignore_permissions=True)

	def test_administrator_cambia_la_suya_y_gestiona(self):
		update_password("Administrator", OLD)
		with patch.object(User, "validate_reset_password"), patch("frappe.auth.LoginManager", create=True):
			with self.assertRaises(frappe.PermissionError):
				self.call(USER + "update_password", "Administrator", new_password=NEW)
			with self.assertRaises(frappe.AuthenticationError):
				self.call(USER + "update_password", "Administrator", new_password=NEW, old_password="la que no es")
			manager = SimpleNamespace(check_password=check_password, login_as=lambda user: None)
			with patch.object(frappe.local, "login_manager", manager, create=True):
				frappe.local.form_dict = frappe._dict()
				cuentas.update_password(NEW, old_password=OLD)
		check_password("Administrator", NEW)
		user = frappe.get_doc("User", EMP)
		user.new_password, user.first_name = NEW, "Otra"
		user.save()
		check_password(EMP, NEW)
		rename_doc("User", EMP, "ut.cuentas.y@example.com", force=True, show_alert=False)
		frappe.delete_doc("User", "ut.cuentas.y@example.com", force=True)

	def test_lo_que_kamra_guarda_por_dentro_sigue(self):
		"""Papeles y clave de API con la sesión de otro: kamra/owners.py, service_accounts.py y mcp_access.py."""
		from kamra.owners import _ensure_login, ensure_owner_role
		from kamra.service_accounts import _new_secret
		ensure_owner_role()
		frappe.set_user(OTRO)  # nosemgrep: frappe-setuser -- quien tiene la sesión
		user = frappe.get_doc("User", EMP)
		user.flags.ignore_permissions = True
		user.add_roles("Owner")
		user.remove_roles("Owner")
		self.assertTrue(_new_secret(EMP)["api_secret"])
		_ensure_login("ut.cuentas.duena@example.com", "Dueña")
		for change in ({"enabled": 0}, {"last_name": "Otra"}, {"username": "otra"}, {"new_password": NEW}):
			user = frappe.get_doc("User", EMP)
			user.update(change)
			with self.subTest(change), self.assertRaises(frappe.PermissionError):
				user.save(ignore_permissions=True)
