"""HR-469: la puerta de entrada (kamra_uy/puerta.py y kamra_uy/wsgi.py). Cada guarda, con la petición que cortaba el
«hackeo», y la tabla de lo que de verdad entra —la web, el panel, los avisos de fuera, el conserje y el vigía—, que sigue
pasando. Las peticiones son de werkzeug y sus datos los lee `frappe.app.make_form_dict`, como en el servidor."""

from types import SimpleNamespace
from unittest.mock import patch

import frappe
from frappe.app import make_form_dict
from frappe.auth import LoginManager
from frappe.sessions import update_user_metadata
from frappe.tests import IntegrationTestCase
from werkzeug.exceptions import Forbidden, MethodNotAllowed, NotFound, RequestEntityTooLarge
from werkzeug.test import EnvironBuilder

from kamra_uy import puerta, wsgi

API = "/api/method/"
STAFF = "Administrator"


class Puerta(IntegrationTestCase):
	def setUp(self):
		self.form = frappe.local.form_dict
		self.notes = []
		logger = SimpleNamespace(error=self.notes.append)
		patcher = patch.object(puerta.frappe, "logger", lambda *a, **k: logger)
		patcher.start()
		self.addCleanup(patcher.stop)

	def tearDown(self):
		frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- vuelta al usuario de las pruebas
		frappe.local.form_dict = self.form

	def request(self, method, path, **kw):
		return EnvironBuilder(method=method, path=path, base_url="https://hotel.example.test", **kw).get_request()

	def enter(self, method, path, cookie="Guest", key=None, **kw):
		"""Una petición hasta las guardas: `cookie`, el usuario de la sesión del navegador; `key`, el de la clave."""
		request = self.request(method, path, **kw)
		with (patch.object(frappe.local, "request", request, create=True),
		      patch.object(frappe.local, "login_manager", SimpleNamespace(user=cookie), create=True)):
			make_form_dict(request)
			form = frappe.local.form_dict
			frappe.set_user(key or cookie)  # nosemgrep: frappe-setuser -- quien hace la petición de la prueba
			frappe.local.form_dict = form
			puerta.guard()

	def test_los_ganchos_estan_puestos(self):
		self.assertIn("kamra_uy.puerta.guard", frappe.get_hooks("auth_hooks", app_name="kamra_uy"))
		self.assertIn("kamra_uy.puerta.login", frappe.get_hooks("before_login", app_name="kamra_uy"))
		self.assertIn("kamra_uy.puerta.take_turn", frappe.get_hooks("on_login", app_name="kamra_uy"))

	# --- el cmd ---

	def test_un_cmd_que_no_es_el_de_su_direccion_no_pasa(self):
		other = "frappe.client.get_list"
		for kw in ({"query_string": {"cmd": other}}, {"json": {"cmd": other}, "method": "POST"},
		           {"data": {"cmd": other}, "method": "POST"},
		           {"data": {"cmd": other, "x": "1"}, "content_type": "multipart/form-data", "method": "POST"},
		           {"json": {"cmd": ["ping"]}, "method": "POST"}):
			method = kw.pop("method", "GET")
			for path in (f"{API}ping", f"{API}frappe.auth.get_logged_user", "/mcp", "/", "/login", "/hr35", "/api/resource/Guest"):
				for who in ({}, {"cookie": STAFF}, {"key": STAFF}):
					with self.subTest(path=path, method=method, who=who, **kw), self.assertRaises(Forbidden):
						self.enter(method, path, **who, **kw)
		self.assertIn(other, self.notes[0])

	def test_el_cmd_de_su_direccion_y_los_de_la_pagina_de_entrada_pasan(self):
		self.enter("POST", f"{API}ping", json={"cmd": "ping"})
		self.enter("GET", "/api/v2/method/ping", query_string={"cmd": "ping"})
		for cmd in puerta.PAGE_COMMANDS:
			self.enter("POST", "/", data={"cmd": cmd})
		with self.assertRaises(Forbidden):
			self.enter("GET", "/", query_string={"cmd": "frappe.www.login.send_login_link"})
		with self.assertRaises(Forbidden):  # D-HR-200: «olvidé mi contraseña», cerrado
			self.enter("POST", "/", data={"cmd": "frappe.core.doctype.user.user.reset_password", "user": "x@example.com"})

	def test_la_contrasena_solo_se_prueba_en_la_entrada(self):
		"""Con el LoginManager de Frappe: por otra dirección se corta antes de mirar la contraseña."""
		tried = []
		def login(path, form):
			request = self.request("POST", path, data=form)
			with (patch.object(frappe.local, "request", request, create=True),
			      patch.object(frappe.local, "form_dict", frappe._dict(form)),
			      patch.object(LoginManager, "run_trigger", lambda me, event="": event == "before_login" and puerta.login(me)),
			      patch.object(LoginManager, "authenticate", side_effect=lambda **k: tried.append(path) or frappe.throw("mala"))):
				LoginManager()
		form = {"cmd": "login", "usr": "nadie@example.com", "pwd": "x"}
		for path in (f"{API}ping", "/app", "/mcp", "/hr35", f"{API}login/"):
			with self.subTest(path), self.assertRaises(Forbidden):
				login(path, form)
		self.assertEqual(tried, [])
		for path in sorted(puerta.LOGIN_PATHS):
			with self.subTest(path), self.assertRaises(frappe.ValidationError):
				login(path, form)
		self.assertEqual(tried, sorted(puerta.LOGIN_PATHS))

	# --- la dirección con cola ---

	def test_una_direccion_con_cola_no_existe(self):
		"""Frappe ejecuta el método de /api/method/f/x, y las reglas del borde acaban en «f» o «f/»."""
		notice = "kamra.payments.razorpay_webhook"
		for path in (f"{API}{notice}/x", f"/api/v1/method/{notice}/x", f"{API}{notice}//", f"{API}{notice}/%0A",
		             f"{API}{notice}%2Fx", "/api/v2/method/User/reset_password"):
			for who in ({}, {"cookie": STAFF}, {"key": STAFF}):
				with self.subTest(path, **who), self.assertRaises(NotFound):
					self.enter("POST", path, json={}, **who)
		for path in (f"{API}{notice}/", f"/api/v2/method/{notice}", "/api/resource/Folio/F-1", "/api/v2/document/Folio/F-1"):
			self.enter("POST", path, json={})

	# --- el GET con la sesión abierta ---

	def test_un_enlace_pulsado_con_la_sesion_abierta_no_hace_nada(self):
		audit, pay = "kamra.api.run_night_audit", "kamra.whatsapp.send_payment_request"
		for path, query in (
			(API + audit, {"property": "HR", "acknowledge": "[]"}), ("/api/v1/method/" + audit, {}),
			("/api/v2/method/" + audit, {}), (API + audit + "/", {}), (API + pay, {"reservation": "RES-1", "amount": "500"}),
			(API + "kamra.api.add_folio_payment", {}), (API + "kamra_uy.notifications.pago.add_folio_payment", {}),
			(API + "kamra_uy.fiscal.api.record_manual", {}),
			# las vueltas: otra función de Frappe que la ejecuta, y las de un documento
			(API + "frappe.desk.search.search_link", {"doctype": "HR", "txt": "", "query": audit}),
			(API + "frappe.desk.treeview.get_all_nodes", {"doctype": "HR", "label": "", "parent": "", "tree_method": audit}),
			(API + "frappe.model.mapper.make_mapped_doc", {"method": audit, "source_name": "HR"}),
			(API + "run_doc_method", {"dt": "Folio", "dn": "F-1", "method": "x"}),
			(API + "frappe.handler.run_doc_method", {"dt": "Folio", "dn": "F-1", "method": "x"}),
			("/api/resource/Folio/F-1", {"run_method": "x"}), ("/api/v2/document/Folio/F-1/method/x", {}),
		):
			with self.subTest(path, **query), self.assertRaises(MethodNotAllowed):
				self.enter("GET", path, cookie=STAFF, query_string=query)
		# el panel, por POST, y una integración con su clave, por GET, siguen
		self.enter("POST", API + audit, cookie=STAFF, json={"property": "HR"})
		self.enter("GET", API + "kamra.api.booking_options", key=STAFF, query_string={"property": "HR"})

	# --- lo que cuelga el saneado ---

	def test_un_texto_que_cuelga_el_saneado_no_llega(self):
		path = API + "kamra.public_api.search_stay"
		for kw in ({"json": {"listing_slug": "<x" * 32_000}}, {"data": {"listing_slug": "<x" * 32_000}},
		           {"json": {str(i): "<x" * 3_000 for i in range(10)}}):
			with self.subTest(str(kw)[:40]), self.assertRaises(RequestEntityTooLarge):
				self.enter("POST", path, **kw)
		self.enter("POST", path, json={"special_requests": "Llegamos <tarde> <3 " * 200})
		self.enter("POST", API + "kamra.public_api.precheckin_upload_id", json={"token": "t", "data": "A" * 5_000_000})
		self.enter("POST", API + "kamra.api.x", cookie=STAFF, json={"html": "<x" * 32_000})

	# --- el tamaño, sin leer el cuerpo ---

	def size(self, path, size, cookie=None, live=False, **headers):
		headers = {k.replace("_", "-"): v for k, v in headers.items()}
		if cookie:
			headers["Cookie"] = f"sid={cookie}"
		request = self.request("POST", path, headers=headers)
		request.environ["CONTENT_LENGTH"] = str(size) if size is not None else ""
		request.environ["wsgi.input"] = None  # leerlo sería un error
		with patch.object(wsgi, "_live_session", lambda *a: live):
			refused = wsgi.refusal(request)
		return refused.code if refused else None

	def test_el_cuerpo_de_quien_no_ha_entrado_tiene_tope(self):
		book, big = API + "kamra.public_api.book", 25 * wsgi.MB
		self.assertEqual(self.size(book, 100 * wsgi.KB), None)
		self.assertEqual(self.size(book, 300 * wsgi.KB), 413)
		self.assertEqual(self.size("/", big), 413)
		self.assertEqual(self.size(book, big, cookie="Guest"), 413)
		self.assertEqual(self.size(book, big, cookie="inventada"), 401)
		self.assertEqual(self.size(API + "upload_file", big, cookie="buena", live=True), None)
		self.assertEqual(self.size(book, big, Authorization="token a:b"), 413)
		for nothing in ("x", "x a:b", "token", "token ", "token a b"):  # Frappe sigue como invitado, o lo rechaza
			self.assertEqual(self.size(book, wsgi.MB, Authorization=nothing), 413, nothing)
		self.assertEqual(self.size(book, None, Transfer_Encoding="chunked"), 411)
		self.assertEqual(self.size(API + "kamra.assistant_conversations.send", wsgi.MB, Authorization="token a:b"), None)
		for method, real in (("kamra.public_api.precheckin_upload_id", 5_700_000), ("kamra.public_api.precheckin_submit", 4_000_000),
		                     ("kamra.whatsapp.webhook", 3_000_000), ("kamra.channel_manager.webhook", 200_000),
		                     ("kamra_uy.payments.webhook.core_event", 100_000), ("kamra_uy.fiscal.webhook.core_event", 100_000)):
			self.assertEqual(self.size(API + method, real), None, method)
			self.assertEqual(self.size(API + method, big), 413, method)

	# --- lo de verdad sigue pasando ---

	def test_las_peticiones_de_verdad_pasan(self):
		for method, path, kw in (
			# la web (web/src/booking/kamra.ts), sin sesión
			("GET", "kamra.public_api.default_property", {}),
			("GET", "kamra.public_api.showcase", {"query_string": {"property": "HR"}}),
			("GET", "kamra.public_api.search_stay", {"query_string": {"property": "HR", "check_in_date": "2027-01-10"}}),
			("GET", "kamra.public_api.booking_status", {"query_string": {"token": "t"}}),
			("POST", "kamra.public_api.booking_status", {"data": {"token": "t"}}),
			("POST", "kamra.public_api.book", {"data": {"property": "HR", "special_requests": "cuna & vista <3"}}),
			("POST", "kamra_uy.payments.card.pay", {"data": {"token": "t", "card_token": "c"}}),
			("POST", "kamra_uy.payments.link_page.view", {"data": {"token": "t"}}),
			("POST", "kamra_uy.contact.form.send", {"data": {"mensaje": "¿Aceptan perros?"}}),
			("POST", "kamra.public_api.precheckin_submit", {"json": {"token": "t", "signature": "data:image/png;base64,AA"}}),
			# los avisos de fuera y de core
			("POST", "kamra.channel_manager.webhook", {"query_string": {"connection": "CMC-1"}, "json": {"event": "booking", "payload": {}}}),
			("GET", "kamra.whatsapp.webhook", {"query_string": {"hub.mode": "subscribe", "hub.challenge": "7"}}),
			("POST", "kamra.whatsapp.webhook", {"json": {"object": "whatsapp_business_account", "entry": []}}),
			("POST", "kamra_uy.payments.webhook.core_event", {"json": {"type": "payment.updated"}}),
			("POST", "kamra_uy.fiscal.webhook.core_event", {"json": {"type": "cfe.updated"}}),
			# el vigía y los guiones de despliegue
			("GET", "ping", {}), ("GET", "kamra_uy.health.status", {}), ("GET", "frappe.auth.get_logged_user", {}),
			("POST", "login", {"json": {"usr": "a@example.com", "pwd": "x"}}),
		):
			with self.subTest(f"{method} {path}"):
				self.enter(method, API + path, **kw)
		# el conserje, con su clave
		for method in ("kamra.apps.property_profile", "kamra.api.property_locale", "kamra.api.booking_options",
		               "kamra.guest_booking.search", "kamra.assistant_conversations.context", "kamra.assistant_conversations.media"):
			with self.subTest(method):
				self.enter("GET", API + method, key=STAFF, query_string={"property": "HR"})
		# el panel y el escritorio, con la sesión abierta
		for path, query in ((f"{API}{m}", {"property": "HR", "message": "m"}) for m in sorted(puerta.READS)):
			with self.subTest(path):
				self.enter("GET", path, cookie=STAFF, query_string=query)
		for path, query in (
			(f"{API}kamra.languages.enabled_ui_languages", {}), (f"{API}kamra.public_api.site_info", {}),
			("/api/resource/Property/HR", {}), ("/api/resource/Room%20Type", {"fields": '["name"]'}),
			(f"{API}frappe.desk.search.search_link", {"doctype": "Guest", "txt": "a"}),
			(f"{API}frappe.desk.form.load.getdoc", {"doctype": "Guest", "name": "G-1"}),
			(f"{API}frappe.utils.print_format.download_pdf", {"doctype": "Folio", "name": "F-1"}),
			("/kamra/front-desk", {}), ("/facturas", {"property": "HR"}), ("/recibo", {"n": "R", "k": "k"}),
			("/private/files/id.jpg", {}),
		):
			with self.subTest(path):
				self.enter("GET", path, cookie=STAFF, query_string=query)
		self.enter("POST", f"{API}kamra.api.front_desk_snapshot", cookie=STAFF, json={"property": "HR"})
		self.assertEqual(self.notes, [])

	def test_lo_que_se_abre_por_get_existe(self):
		for name in puerta.READS:
			self.assertIn(frappe.get_attr(name), frappe.whitelisted, name)


class Turno(IntegrationTestCase):
	def test_dos_entradas_a_la_vez_con_la_misma_cuenta_entran_las_dos(self):
		"""Otra entrada apunta su hora en el User cuando esta ya ha leído la base: Frappe apunta la suya sin caerse."""
		own = frappe.local.db
		self.addCleanup(setattr, frappe.local, "db", own)  # la primera segunda conexión se queda puesta
		own.commit()  # nosemgrep: frappe-manual-commit -- la foto de esta entrada empieza aquí
		own.get_value("User", STAFF, "last_active")
		with self.secondary_connection():
			update_user_metadata(STAFF, last_active=frappe.utils.now())
			frappe.db.commit()  # nosemgrep: frappe-manual-commit -- la otra entrada, ya guardada
		frappe.local.db = own
		request = EnvironBuilder(method="POST", path=f"{API}login").get_request()
		with patch.object(frappe.local, "request", request, create=True):
			for hook in frappe.get_hooks("on_login", app_name="kamra_uy"):
				frappe.get_attr(hook)(SimpleNamespace(user=STAFF))
		now = frappe.utils.now()
		update_user_metadata(STAFF, last_login=now, last_active=now)
		self.assertEqual(str(own.get_value("User", STAFF, "last_login")), now)
