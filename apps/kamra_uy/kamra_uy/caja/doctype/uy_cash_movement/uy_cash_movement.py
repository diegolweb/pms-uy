# Copyright (c) 2026, Hotel Roosevelt
# License: AGPL-3.0. See license.txt

import frappe
from frappe.model.document import Document
from frappe.utils import cstr, flt

from kamra_uy.caja import rules


class UYCashMovement(Document):
	"""Un movimiento de Caja Mayor (HR-484, D-HR-153): lo que el hotel cobró de verdad, con el importe puesto a mano.
	Las personas lo cambian por kamra_uy.caja.api (que decide quién puede qué, D-SC-8/9); aquí quedan las reglas que
	valen también si alguien lo guarda por otro camino (Desk, una consola): D-SC-3 (uno por reserva, en la base) y D-SC-8
	(montos, borrado, la bandera «La factura no coincide»)."""

	def validate(self):
		self.amount = flt(self.amount, 2)
		if self.reservation:
			res = frappe.db.get_value("Reservation", self.reservation, ["property", "guest", "guest_name", "group_booking"],
			                          as_dict=True)
			if not res:
				frappe.throw(rules.NO_RESERVATION.format(name=self.reservation), frappe.DoesNotExistError)
			self.property = res.property
			self.guest_name = rules.guest_name(res) or None
			if res.group_booking and self.payment_method == rules.FROM_KAMRA:
				self.includes_paid = rules.YES  # documenta lo ya cobrado en Kamra: no se pregunta (HR-512)
			if self.payment_method in rules.GUESTS_OWN:
				self.virtual_card = None  # dinero del huésped: no se pregunta por la tarjeta virtual (HR-559)
			if not cstr(self.description).strip():
				self.description = rules.default_description(self.reservation)
		if not self.property:
			frappe.throw(rules.NEEDS_PROPERTY)
		if not self.movement_date:
			from kamra.business_date import hotel_today

			self.movement_date = hotel_today(self.property)
		problem = rules.amount_problem(self.amount, bool(self.reservation))
		if problem:
			frappe.throw(problem)
		if self.invoice_cfe:
			self.had_invoice = 1  # para siempre: un manual que tuvo factura (aunque anulada) ya no se borra
		self.invoice_mismatch = int(rules.mismatch(self))

	def on_update(self):
		from kamra_uy.caja.saldo import close_links_over

		# un enlace abierto no pide lo ya pagado en Caja (HR-553d); borrar uno solo deja pedir más, nunca de más
		close_links_over(self.reservation)

	def on_trash(self):
		problem = rules.delete_problem(self)
		if problem:
			frappe.throw(problem, rules.CajaConflict)

	def after_delete(self):
		"""Los números `CM-…` no se reutilizan (L39-2): al borrar el último, Frappe hace retroceder la serie
		(`delete_doc.update_naming_series` → `revert_series_if_last`) y el siguiente movimiento volvería a llevar el
		número del borrado, el de un recibo que quizá ya se imprimió. Aquí, en la misma transacción y con la fila de la
		serie aún bloqueada por ese retroceso, la serie vuelve a quedar como mínimo en el número borrado."""
		prefix = cstr(self.meta.autoname).rsplit(".", 1)[0]  # «CM-.#####» → «CM-», la fila de `tabSeries`
		if prefix and cstr(self.name).startswith(prefix) and self.name[len(prefix):].isdigit():
			frappe.db.sql("UPDATE `tabSeries` SET `current` = GREATEST(`current`, %s) WHERE `name` = %s",
			              (int(self.name[len(prefix):]), prefix))
