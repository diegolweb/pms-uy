"""With nobody's choice, the site's language (System Settings) and not the browser's nor English:
the panel's page, Frappe's sign-in and a "not found", the refusals of the sign-in, the reports and
the welcome email. What the website and the guests ask (/api) keeps following the guest's browser.

bench run-tests --module kamra.tests.test_site_language"""

import threading
from io import StringIO
from os.path import exists
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from werkzeug.test import Client

from kamra import custom_reports, languages
from kamra.guest_text import guest_date


class TestSiteLanguage(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.before = frappe.db.get_single_value("System Settings", "language")
		cls.speak("es")

	@classmethod
	def tearDownClass(cls):
		cls.speak(cls.before)
		super().tearDownClass()

	@classmethod
	def speak(cls, code):
		frappe.db.set_single_value("System Settings", "language", code)
		frappe.db.commit()  # nosemgrep: frappe-manual-commit -- the requests below have their own connection
		frappe.clear_cache()

	def ask(self, path: str, browser: str | None = "en-US,en;q=0.9", method="GET", cookie=None, **headers):
		"""What the site answers a browser with no session: (status, text)."""
		from frappe.app import application
		got = {}

		def run():
			sent = {"X-Frappe-Site-Name": self.site, **{k.replace("_", "-"): v for k, v in headers.items()}}
			if browser:
				sent["Accept-Language"] = browser
			client = Client(application)
			if cookie:
				client.set_cookie("preferred_language", cookie)
			answer = client.open(path, method=method, headers=sent)
			got["it"] = answer.status_code, answer.get_data(as_text=True)

		self.site = frappe.local.site
		thread = threading.Thread(target=run)
		thread.start()
		thread.join()
		return got["it"]

	def test_a_page_with_no_session_is_in_the_sites_language(self):
		for browser in ("en-US,en;q=0.9", "fr-FR,fr;q=0.9", None):
			with self.subTest(browser):
				status, page = self.ask("/login", browser)
				self.assertEqual(status, 200)
				self.assertIn('<html lang="es"', page)
				self.assertIn("Contraseña", page)
				self.assertIn("<title>Iniciar sesión</title>", page)
				status, page = self.ask("/ut-no-such-page", browser)
				self.assertEqual(status, 404)
				self.assertIn('<html lang="es"', page)
				self.assertIn("Página no encontrada", page)
		for asked in ({"path": "/login?_lang=en"}, {"path": "/login", "cookie": "en"}):
			with self.subTest(asked):
				self.assertIn('<html lang="en"', self.ask(**asked)[1])

	def test_the_panels_page_carries_the_sites_language(self):
		shell = '<!doctype html><html lang="en"><head></head><body></body></html>'
		with patch("builtins.open", _shell(shell)), patch("os.path.exists", _exists):
			for path in ("/kamra/login", "/kamra/hk", "/kamra/update-password", "/kamra/checkin/x"):
				with self.subTest(path):
					page = self.ask(path)[1]
					self.assertIn('<html lang="es"', page)
					self.assertIn('window.kamra_site_lang = "es"', page)
		for raw, expected in (("es-UY", "es"), ("zh", "zh-CN"), ("pt-BR", "pt"), ("fr", "en")):
			with self.subTest(raw), patch.object(languages, "site_language", lambda raw=raw: raw):
				self.assertEqual(languages.site_ui_language(), expected)

	def test_the_api_still_follows_the_caller(self):
		seen = []
		with patch("kamra.languages.enabled_codes", lambda: seen.append(frappe.local.lang) or ["en"]):
			for browser in ("en-US", "pt-BR", "fr-FR"):
				self.ask("/api/method/kamra.languages.enabled_ui_languages", browser)
			self.ask("/api/method/kamra.languages.enabled_ui_languages", "en-US", X_Kamra_Language="pt")
		self.assertEqual([s[:2] for s in seen], ["en", "pt", "fr", "pt"])

	def test_the_sign_in_refuses_in_the_panels_language_else_the_sites(self):
		wrong = "/api/method/login?usr=ut-nobody@example.com&pwd=x"
		seen = []
		with patch("frappe.auth.LoginManager.authenticate", lambda *a, **k: (
				seen.append(frappe.local.lang), frappe.throw("no", frappe.AuthenticationError))):
			self.ask(wrong, method="POST")
			self.ask(wrong, method="POST", X_Kamra_Language="pt")
			# the code of the second step: the panel compares Frappe's own words
			self.ask(wrong + "&tmp_id=x", method="POST")
		self.assertEqual(seen, ["es", "pt", "en"])

	def test_the_maintenance_page(self):
		config = frappe.get_site_config
		with patch("frappe.get_site_config", lambda *a, **k: frappe._dict(config(*a, **k), maintenance_mode=1)):
			status, page = self.ask("/kamra/login", Accept="text/html")
		self.assertEqual(status, 503)
		self.assertIn("El sistema se está actualizando", page)

	def test_what_is_written_with_no_language_said(self):
		self.assertEqual(guest_date("2027-01-06", None), "06-01-2027")
		self.assertEqual(guest_date("2027-01-06", "en"), "6 Jan 2027")
		payload = {"title": "x", "property": "p", "from_date": "a", "to_date": "b", "row_count": 0, "dataset": "x",
		           "columns": [{"id": "date", "label": "Date"}], "rows": []}
		with (patch.object(custom_reports, "assert_property_access"),
		      patch.object(custom_reports, "_run_dataset", lambda *a, **k: dict(payload))):
			for lang, expected in ((None, "Fecha"), ("en", "Date")):
				with self.subTest(lang):
					out = custom_reports.run_custom_report("p", "x", format="csv", lang=lang)
					self.assertEqual(out["content"].split()[0], expected)


INDEX = "public/frontend/index.html"
_open = open


def _exists(path):
	return str(path).endswith(INDEX) or exists(path)


def _shell(html):
	"""`open` that reads the built page from here: a checkout has no build."""
	def opened(path, *args, **kwargs):
		return StringIO(html) if str(path).endswith(INDEX) else _open(path, *args, **kwargs)
	return opened
