"""Las páginas del huésped con el marco de los correos (HR-415): /recibo y /pago salen con el logo arriba y el pie del
correo, en el idioma de la página; sin marca aplicada, como antes. Que el correo no cambia lo dicen test_correo.py y,
aquí, que la página lleva las mismas piezas que el correo.

Lo corre `bench run-tests --app kamra_uy`.
"""

from __future__ import annotations

import os

import frappe

from kamra_uy.branding import correo, pagina
from kamra_uy.branding.tests.fixtures import MARCA
from kamra_uy.branding.tests.test_correo import CorreoTestCase
from kamra_uy.www import pago, recibo

WWW = os.path.dirname(recibo.__file__)


def pinta(modulo, form: dict) -> str:
	"""La página como la sirve Frappe: get_context y su plantilla, con `form` de parámetros."""
	frappe.local.form_dict = frappe._dict(form)
	ctx = frappe._dict()
	modulo.get_context(ctx)
	with open(os.path.join(WWW, modulo.__name__.rsplit(".", 1)[1] + ".html"), encoding="utf-8") as f:
		return frappe.render_template(f.read(), ctx)


class PaginaTestCase(CorreoTestCase):
	def tearDown(self):
		frappe.local.form_dict = frappe._dict()
		super().tearDown()


class TestPaginaSinMarca(PaginaTestCase):
	def test_sin_marca_las_paginas_salen_sin_marco(self):
		self.assertIsNone(pagina.marco("es"))
		for html in (pinta(recibo, {}), pinta(pago, {"status": "approved"})):
			self.assertNotIn("con-marca", html)
			self.assertNotIn("data-marca", html)
			self.assertIn('<main', html)


class TestPaginaConMarca(PaginaTestCase):
	def setUp(self):
		super().setUp()
		self.aplicar()

	def test_recibo_y_pago_llevan_el_logo_arriba_y_el_pie_abajo(self):
		for pagina_ in (pinta(recibo, {"n": "UT-1", "k": "0" * 32}), pinta(pago, {"status": "approved"})):
			self.assertIn('content="noindex"', pagina_)
			self.assertIn('content="no-referrer"', pagina_)
			html = pagina_[pagina_.index("<body"):]  # la hoja del <head> también nombra [data-marca="pie"]
			self.assertTrue(html.startswith('<body class="con-marca">'))
			cabecera, main, pie = (html.index('data-marca="enlace-logo"'), html.index("<main"),
			                       html.index('data-marca="pie"'))
			self.assertLess(cabecera, main)
			self.assertLess(html.index("</main>"), pie)
			self.assertIn(MARCA["idiomas"]["es"]["derechos"], html)

	def test_el_marco_es_el_del_correo_en_el_idioma_de_la_pagina(self):
		for idioma in ("es", "pt", "en"):
			m = pagina.marco(idioma)
			envuelto = correo.envolver("<p>UT</p>", idioma)
			self.assertIn(m["cabecera"], envuelto)
			pie = m["pie"][m["pie"].index("<td"):m["pie"].rindex("</td>") + 5]
			self.assertIn(pie, envuelto)
			self.assertIn(MARCA["idiomas"][idioma]["derechos"], pie)
		self.assertEqual(pagina.marco("pt-BR")["pie"], pagina.marco("pt")["pie"])

	def test_el_pie_lleva_su_letra_y_un_enlace_legal_baja_entero_sin_nowrap(self):
		"""HR-415b: a 390 px «Condiciones de reserva y cancelación» se partía teniendo sitio. El <p> de la página pisaba la
		letra del pie (16 o 18,4 px en vez de los 14 de su celda) y el corte caía dentro del enlace; en bloque, baja entero a
		la línea siguiente. Sin nowrap: si no cabe en ninguna línea (360 px), se parte y no hay desplazamiento lateral."""
		estilo = pagina.marco("es")["estilo"]
		self.assertIn(".con-marca .marco-pie p { font-size: inherit; line-height: inherit; }", estilo)
		self.assertIn(".con-marca .marco-pie p a { display: inline-block; }", estilo)
		self.assertNotIn("nowrap", estilo)
