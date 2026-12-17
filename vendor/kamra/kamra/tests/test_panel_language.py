"""The server answers in the language the panel is shown in, not in the account's; what it keeps on a
booking does not follow the panel.

bench run-tests --module kamra.tests.test_panel_language"""

import frappe
from werkzeug.test import EnvironBuilder
from werkzeug.wrappers import Request

from kamra import api
from kamra.panel_language import HEADER, use_panel_language
from kamra.tests.audit_fixtures import AuditTestCase, d, make_guest, make_property, make_reservation, make_room_type

EN = "Type the new guest's name, or pick an existing guest."
ES = "Escriba el nombre del nuevo huésped o elija un huésped existente."


class TestPanelLanguage(AuditTestCase):
	def setUp(self):
		super().setUp()
		for key in ("request", "lang", "kept_lang"):
			self.addCleanup(setattr, frappe.local, key, getattr(frappe.local, key, None))
		prop = make_property("UT Panel Language")
		self.res = make_reservation(prop, make_room_type(prop), d(0), d(1)).name

	def panel(self, code: str | None):
		"""A call of an account in English from a panel shown in `code` (None: no panel)."""
		frappe.local.lang, frappe.local.kept_lang = "en", None
		frappe.local.request = Request(EnvironBuilder(headers={HEADER: code} if code else {}).get_environ())
		use_panel_language()

	def test_a_notice_comes_in_the_panels_language_and_what_is_kept_does_not(self):
		for code, expected in ((None, EN), ("es", ES), ("xx", EN)):
			with self.subTest(code):
				self.panel(code)
				with self.assertRaises(frappe.ValidationError) as caught:
					api.change_booking_guest(self.res, "")
				self.assertEqual(str(caught.exception), expected)
				self.assertEqual(frappe.local.lang, "es" if code == "es" else "en")
		self.panel("es")
		api.change_booking_guest(self.res, make_guest("UT Panel Other"))
		kept = frappe.get_all("Comment", {"reference_name": self.res, "comment_type": "Comment"}, pluck="content")
		self.assertTrue([c for c in kept if c.startswith("Guest changed from ")], kept)
