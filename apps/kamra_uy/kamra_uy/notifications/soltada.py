"""El correo al huésped de una reserva que se soltó con su pago sin aprobar (HR-444).

La web le dijo «Tu pago está en proceso. Te avisaremos cuando se acredite». Un pago en revisión no alarga el plazo de la
reserva (D-HR-122): si Mercado Pago no lo aprobó a tiempo, Kamra suelta la reserva (kamra.reservation_state.expire_holds),
anula el enlace y core cancela el pago pendiente; este correo se lo dice. Va al huésped o, si no tiene correo, a quien escribió el
suyo en «Pagar tu reserva» (HR-427), con la marca y el idioma de la reserva, como el de contacto (HR-430). Nunca lanza.
"""

from __future__ import annotations

import frappe

from kamra_uy.notifications import confirmation, contacto
from kamra_uy.notifications.texts import SOLTADA

LOG_TITLE = "kamra_uy: correo de la reserva soltada sin enviar"


def on_released(doc) -> None:
	"""El hook `kamra_hold_released_in_review` de Kamra."""
	from kamra_uy.payments import link_page

	savepoint = "kamra_uy_soltada"
	frappe.db.savepoint(savepoint)
	try:
		folio = frappe.db.get_value("Folio", {"reservation": doc.name, "folio_type": "Guest"},
		                            ["name", link_page.PAYER_EMAIL_FIELD], as_dict=True)
		to = confirmation.guest_email(doc) or ((folio.get(link_page.PAYER_EMAIL_FIELD) if folio else None) or "").strip()
		if folio:
			link_page.forget_payer_email(folio.name)
		if not to:
			return
		mail = compose(doc, to)
		cola = frappe.sendmail(recipients=[to], subject=mail["subject"], message=mail["message"], sender=mail["sender"],
		                       reply_to=mail["reply_to"], reference_doctype="Reservation", reference_name=doc.name)
		if mail.get("texto"):
			from kamra_uy.branding import correo

			correo.solo_texto(cola, mail["texto"])
	except Exception as e:
		frappe.db.rollback(save_point=savepoint)
		# sin traza: ni el destinatario ni el texto (HR-21)
		frappe.log_error(title=LOG_TITLE, message=type(e).__name__, reference_doctype="Reservation",
		                 reference_name=doc.name)


def compose(doc, to: str) -> dict:
	guest = frappe.db.get_value("Guest", doc.guest, ["name", "first_name", "full_name", "email"], as_dict=True) \
		if doc.guest else None
	ctx = frappe._dict(property=doc.property, reservation=doc, guest=guest)
	idioma = contacto.compose(ctx, "", to)["idioma"]
	return contacto.compose(ctx, SOLTADA[idioma], to)
