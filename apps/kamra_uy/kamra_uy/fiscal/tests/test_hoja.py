"""La hoja impresa de una factura (/factura, 72C), como la sirve Frappe: lo que la DGI manda en cada tipo, y quién la ve."""

from __future__ import annotations

import re
from unittest.mock import patch

import frappe
from kamra.tests.audit_fixtures import AuditTestCase, ensure_user

from kamra_uy.core.client import CoreError
from kamra_uy.fiscal import connector, model
from kamra_uy.payments.tests.fixtures import PROP, make_uy_property

DESK, HOUSEKEEPER = "hoja-recepcion-ut@example.com", "hoja-limpieza-ut@example.com"
QR = "https://www.efactura.dgi.gub.uy/consultaQR/cfe?219999990016,{type},A,39,110.00,08/01/2027,2vly3%2BrzG5"
TOTALS = {"exempt": "0.00", "export": "0.00", "net_minimum": "100.00", "net_basic": "0.00", "rate_minimum": "10",
          "rate_basic": "22", "iva_minimum": "10.00", "iva_basic": "0.00", "total": "110.00", "payable": "110.00"}
# lo que manda la DGI en todos; lo de cada tipo, en la prueba
ALL = ("RUC 219999990016", "Hotel de prueba SAS", "Calle Inventada 1", "Serie A N.º 39", "Contado", "Fecha: 08/01/2027",
       "Código de seguridad: 2vly3+", "Res. 1048/2014", "I.V.A. al día", "CAE N.º 90140006406", "Serie A, del 1 al 999",
       "CAE Fecha de vencimiento 08/12/2027")


def printed(kind: int) -> dict:
	"""Lo que da core (`getCfePrint`) de un comprobante del tipo `kind`."""
	export, note = kind in (121, 122), kind in (102, 112, 122)
	receiver = {"doc_type": 2 if kind in (111, 112) else 5, "doc": "211234560019" if kind in (111, 112) else "ZZ0000000",
	            "doc_country": "Argentina", "name": "UT <Cliente>", "street": "Avenida Inventada 456", "city": "Rosario"}
	return {
		"type_code": kind, "serie": "A", "number": "39", "issue_date": "2027-01-08", "payment_form": "cash", "currency": "USD",
		"fx_rate": "41.572", "receiver": receiver,
		"emitter": {"rut": "219999990016", "name": "Hotel de prueba SAS", "address": "Calle Inventada 1", "city": "Ciudad"},
		"lines": [{"name": "Alojamiento 08/01/2027 · Doble", "quantity": "1", "unit_price": "100.00", "amount": "100.00"}],
		"totals": {**TOTALS, "export": "110.00", "net_minimum": "0.00", "iva_minimum": "0.00"} if export else TOTALS,
		**({"reference": {"type_code": kind - 1, "serie": "A", "number": "7", "date": "2027-01-02", "reason": "UT motivo"}}
		   if note else {}),
		"addendum": "Huéspedes:\nUT Huésped · Nacionalidad: AR", "resolution": "1048/2014",
		"verify_url": "http://gsoft.test", "security_code": "2vly3+", "qr_url": QR.format(type=kind),
		"cae": {"id": "90140006406", "from": "1", "to": "999", "expires_on": "2027-12-08"},
	}


class Core:
	def __init__(self):
		self.kind, self.down = 101, False

	def get(self, path: str) -> dict:
		if self.down:
			raise CoreError(503, "upstream_unavailable", "UT", retryable=True)
		return printed(self.kind)


class TestHoja(AuditTestCase):
	properties = (PROP,)

	def setUp(self):
		super().setUp()
		make_uy_property()
		ensure_user(DESK, ["Front Desk"])
		ensure_user(HOUSEKEEPER, ["Housekeeping"])
		self.core = Core()
		self._stack.enter_context(patch.object(connector, "client_for", return_value=(PROP, self.core)))

	def row(self, **over) -> str:
		return frappe.get_doc({"doctype": "UY CFE", "property": PROP, "kind": "Original", "status": "Sent", "core_status": "issued",
		                       "issued_via": "provider", "core_cfe_id": frappe.generate_hash(), **over}).insert(ignore_permissions=True).name

	def open(self, name: str, user: str = DESK) -> tuple[int, str]:
		"""El estado y el texto de la página, sin etiquetas."""
		from frappe.utils import set_request
		from frappe.website.serve import get_response

		frappe.set_user(user)  # nosemgrep: frappe-setuser -- test fixture
		saved = getattr(frappe.local, "request", None)
		try:
			set_request(method="GET", path="/factura", query_string=f"n={name}")
			with patch.dict(frappe.form_dict, {"n": name}, clear=True):
				response = get_response("factura")
		finally:
			frappe.local.request = saved
			frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- test fixture
		self.html = response.get_data(as_text=True)
		body = self.html[self.html.index("<body"):]
		body = body.replace("</span>", ":</span>")  # los dos puntos los pone la hoja de estilos
		return response.status_code, re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", body)).replace(" :", ":")

	def test_each_type_carries_what_the_dgi_asks_and_only_the_staff_opens_it(self):
		name = self.row()
		self.assertEqual(model.print_url({"name": name, "core_status": "issued", "issued_via": "provider"}), f"/factura?n={name}")
		iva = ("Neto gravado al 10 % 100,00", "I.V.A. 10 % 10,00", "Total a pagar USD 110,00")
		for kind, title, own in (
			(101, "e-Ticket", ("CONSUMO FINAL", "Pasaporte: ZZ0000000 (Argentina)", "verificar comprobante en gsoft.test", *iva)),
			(102, "Nota de Crédito de e-Ticket", ("CONSUMO FINAL", "Corrige: e-Ticket A-7 del 02/01/2027", "UT motivo")),
			(111, "e-Factura", ("RUC COMPRADOR 211234560019", "Avenida Inventada 456, Rosario", "en www.dgi.gub.uy", *iva)),
			(112, "Nota de Crédito de e-Factura", ("RUC COMPRADOR 211234560019", "Corrige: e-Factura A-7 del 02/01/2027")),
			(121, "e-Factura Exportación", ("Domicilio: Avenida Inventada 456, Rosario", "Exportación y asimiladas 110,00")),
			(122, "Nota de Crédito de e-Factura Exportación", ("Corrige: e-Factura Exportación A-7 del 02/01/2027",)),
		):
			self.core.kind = kind
			status, text = self.open(name)
			self.assertEqual(status, 200)
			for part in (*ALL, f" {title} Serie", "UT &lt;Cliente&gt;", "ADENDA Huéspedes: UT Huésped", *own):
				self.assertIn(part, text, kind)
			self.assertEqual(self.html.count("<svg"), 1)
		self.assertNotIn("Ref. HR", text)
		# quien entró al régimen sin resolución (desde noviembre de 2018): su fecha
		data = {k: v for k, v in printed(101).items() if k != "resolution"}
		with patch.object(self.core, "get", return_value={**data, "emitter_since": "2024-05-02"}):
			text = self.open(name)[1]
		self.assertIn("Fecha emisor 02/05/2024", text)
		self.assertNotIn("Res. ", text)

		self.assertEqual([self.open(name, user)[0] for user in (HOUSEKEEPER, "Guest", "Administrator")], [403, 403, 200])
		# la apuntada a mano no tiene hoja ni botón; y con core caído, un aviso
		by_hand = self.row(issued_via="portal")
		self.assertIsNone(model.print_url({"name": by_hand, "core_status": "issued", "issued_via": "portal"}))
		self.assertEqual((self.open(by_hand)[0], self.open("no-existe")[0]), (404, 404))
		self.core.down = True
		status, text = self.open(name)
		self.assertEqual(status, 503)
		self.assertIn("Pruebe otra vez en unos minutos", text)
