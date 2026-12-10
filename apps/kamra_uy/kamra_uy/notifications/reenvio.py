"""«Reenviar confirmación de pago»: el correo «pago» de la reserva, otra vez, al correo del huésped (HR-476).

La dirección, el 10-12: «al lado del botón de "Enviar enlace de pago", poner un nuevo botón que diga "Reenviar
confirmación de pago". En caso de que se haya registrado un pago, se activa ese botón, que simplemente volverá a enviar el
email de pago recibido que tenemos. Solamente se activa cuando el pago está completo al 100 %.» Y, el 10-12: «Ok al plan».

Por qué un envoltorio, como HR-419 y HR-473. El botón del panel de la reserva llama a
`kamra.payment_receipt.email_payment_receipt`, que manda un correo neutro de Kamra; hooks.py lo cambia por el de aquí
(`override_whitelisted_methods`).

- D-S476-1 · El correo es el «pago» de `confirmation.compose_pago(res, fila)` tal cual, con `fila` el último cobro del
  huésped: UN correo por pulsación. Aunque el primero de la reserva fuese la confirmación, se reenvía el «pago».
- D-S476-2 · Cuándo (la regla vive en Kamra, `kamra.payment_receipt._check`): confirmada, alojada o finalizada; la cuenta
  se puede calcular ahora; pagada entera según `kamra.api._stay_balance` (lo que pinta la ficha); hay un cobro del
  huésped; el huésped tiene correo.
- D-S476-3 · `fila`: el último cobro del huésped del folio de la reserva (si no, del folio de grupo que ella encabeza),
  sin la tarjeta virtual de la plataforma, sin lo que cobró la plataforma y sin los anticipos movidos de un folio a otro.
- D-S476-4 · Kamra comprueba y da los datos (`payment_receipt_to_email`); aquí solo se compone con la marca.
- D-S476-5 · El tope de Kamra por reserva (5 por hora) y, aquí, un antidoble clic de 60 s; queda en la Email Queue de la
  reserva y en el registro de acciones de Kamra (`email_payment_receipt`, sin la dirección).
- D-S476-6 · El permiso, el de enviar un enlace de pago (`require_perm("Folio", "bill")` y el ámbito de la propiedad).
- D-S476-7 · Al correo del huésped de la reserva (`compose_pago` → `destinatario` → `of_booking`), nunca al de quien
  pagó un enlace. No toca la huella de la confirmación (`SENT_FIELD`, `SENT_TO_FIELD`). No pasa por `send_pago`, que se
  traga los errores y avisa por la campana: aquí el error vuelve al panel.
- D-S476-8 · Las frases de error, en inglés y sin `_()`: las traduce el panel.
"""

from __future__ import annotations

import frappe
from frappe.rate_limiter import rate_limit
from kamra.authz import require_perm

from kamra_uy.notifications import confirmation

LOG_TITLE = "kamra_uy: correo de reenvío de la confirmación de pago sin enviar"
ANTIDOBLE = 60  # segundos: un segundo envío de la misma reserva devuelve el primero sin encolar otro


@frappe.whitelist(methods=["POST"])
@require_perm("Folio", "bill")
@rate_limit(key="reservation", limit=5, seconds=3600)
def email_payment_receipt(reservation: str) -> dict:
	"""`kamra.payment_receipt.email_payment_receipt` con la marca: el correo «pago» del último cobro del huésped."""
	from kamra import payment_receipt

	datos = payment_receipt.payment_receipt_to_email(reservation)
	res = datos["reservation"]
	mail = confirmation.compose_pago(res, datos["row"])
	if not mail:
		frappe.throw("The guest has no email address: add one to send the payment confirmation.")
	clave = frappe.cache.make_key(f"kamra_uy:reenvio_pago:{res.name}")
	if not frappe.cache.set(clave, mail["to"], ex=ANTIDOBLE, nx=True):
		return {"sent_to": mail["to"]}  # el doble clic: ya salió uno hace menos de un minuto
	try:
		confirmation.encolar(mail, res)  # HR-425: al de una plataforma, en texto
	except confirmation.CorreoNoValido:
		frappe.cache.delete(clave)
		frappe.throw("The guest's email address is not valid: correct it in their profile and try again.")
	except Exception as e:
		frappe.cache.delete(clave)
		# sin traza: ni el destinatario ni las variables locales (HR-21)
		frappe.log_error(title=LOG_TITLE, message=type(e).__name__, reference_doctype="Reservation",
		                 reference_name=res.name)
		frappe.throw("The email could not be sent: try again in a moment.")
	payment_receipt.log_payment_receipt_email(res)
	return {"sent_to": mail["to"]}
