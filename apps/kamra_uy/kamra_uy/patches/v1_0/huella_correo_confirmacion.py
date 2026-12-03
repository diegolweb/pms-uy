"""HR-398b: las reservas que ya tenían su correo de confirmación guardan la huella del correo al que salió.

Desde HR-398b, `confirmation.send` guarda en `uy_confirmation_mail_hash` la huella (sha256) del correo al que salió la
confirmación, y Kamra la pregunta (`confirmation.went_to`) antes de mandar al titular el enlace de una gestión de la IA.
Las reservas confirmadas antes no la tienen. Este parche se la pone SOLO si queda prueba de que la confirmación salió a
ese correo, sin inventar: el correo actual del huésped figura como destinatario de un correo de esa reserva en lo que
queda de la cola de correo (Frappe la borra a los 30 días) o en un `Communication` enviado de la reserva. Sin prueba, la
reserva se queda sin huella: sin autoservicio, recepción lo atiende (la campana de siempre). Idempotente: solo toca las
que tienen confirmación y no tienen huella, sin tocar `modified`. Va en [post_model_sync] de patches.txt y crea antes
el campo con `ensure_fields`: el after_migrate, que también lo crea, corre después de los parches.
"""

from __future__ import annotations

from email.utils import getaddresses

import frappe

from kamra_uy.notifications import confirmation


def execute() -> None:
	confirmation.ensure_fields()
	filas = frappe.get_all("Reservation", filters={confirmation.SENT_FIELD: ("is", "set"),
	                                               confirmation.SENT_TO_FIELD: ("is", "not set")},
	                       fields=["name", "guest"])
	puestas = 0
	for fila in filas:
		correo = str(frappe.db.get_value("Guest", fila.guest, "email") or "").strip().lower() if fila.guest else ""
		if correo and _salio_a(fila.name, correo):
			frappe.db.set_value("Reservation", fila.name, confirmation.SENT_TO_FIELD, confirmation.huella(correo),
			                    update_modified=False)
			puestas += 1
	# sin correos: solo cuántas
	print(f"huella_correo_confirmacion: {puestas} de {len(filas)} reservas con su huella")


def _salio_a(reserva: str, correo: str) -> bool:
	"""Si un correo de la reserva salió a `correo`: en la cola de correo que quede o en un Communication enviado."""
	colas = frappe.get_all("Email Queue", filters={"reference_doctype": "Reservation", "reference_name": reserva},
	                       pluck="name")
	if colas:
		destinatarios = frappe.get_all("Email Queue Recipient", filters={"parent": ("in", colas)}, pluck="recipient")
		if correo in {str(d or "").strip().lower() for d in destinatarios}:
			return True
	for texto in frappe.get_all("Communication", filters={"reference_doctype": "Reservation", "reference_name": reserva,
	                                                      "sent_or_received": "Sent"}, pluck="recipients"):
		if correo in {d.strip().lower() for _nombre, d in getaddresses([str(texto or "").replace(";", ",")])}:
			return True
	return False
