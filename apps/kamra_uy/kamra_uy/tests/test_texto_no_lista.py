"""86A: una lista o un objeto donde una función espera un texto (un filtro en lugar de un nombre) se rechaza también en las
de este paquete. La guarda y la prueba que recorre todas las funciones son de Kamra (kamra/text_args.py,
kamra/tests/test_text_args.py); aquí, que el paquete está apuntado y que lo que manda la web a las sustituidas pasa."""

from types import SimpleNamespace
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from kamra import text_args

FILTRO = {"name": ["!=", "x"]}


class TextoNoLista(IntegrationTestCase):
	def pide(self, metodo: str, **datos):
		antes = frappe.local.form_dict
		self.addCleanup(setattr, frappe.local, "form_dict", antes)
		frappe.local.form_dict = frappe._dict(datos)
		with (patch.object(frappe.local, "request", SimpleNamespace(path=f"/api/method/{metodo}"), create=True),
		      patch.object(text_args.frappe, "logger", lambda *a, **k: SimpleNamespace(error=lambda *a: None))):
			text_args.guard()

	def test_el_paquete_y_la_guarda_estan_apuntados(self):
		self.assertIn("kamra_uy", frappe.get_hooks("kamra_text_argument_apps"))
		self.assertIn("kamra.text_args.guard", frappe.get_hooks("before_request"))

	def test_un_filtro_en_lugar_del_nombre_se_rechaza(self):
		for metodo, datos in (("kamra_uy.fiscal.api.record_manual", {"name": FILTRO}),
		                      ("kamra_uy.caja.factura.record_manual", {"uy_cfe": FILTRO}),
		                      ("kamra.api.record_advance", {"reservation": FILTRO}),  # la sustituida
		                      ("kamra.api.record_advance", {"reference": FILTRO}),  # la de Kamra, a la que llega por **kwargs
		                      ("kamra.public_api.book", {"room_type": FILTRO}),
		                      ("kamra.public_api.book_rooms", {"precio": ["x"]})):
			with self.subTest(metodo=metodo, datos=datos), self.assertRaises(frappe.ValidationError):
				self.pide(metodo, **datos)
		frappe.clear_messages()

	def test_lo_que_espera_una_lista_la_sigue_recibiendo(self):
		self.pide("kamra.public_api.book", room_type="x", child_ages=[4], addons=[{"addon": "x"}], uy_resident=1)
		self.pide("kamra.public_api.book_rooms", rooms=[{"room_type": "x", "guests": 2}], seen_total=400)
		self.pide("kamra_uy.caja.api.save_movement", data={"amount": "10"})
