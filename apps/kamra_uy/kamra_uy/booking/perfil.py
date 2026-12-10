"""El perfil de una reserva de la web cuando el teléfono y el nombre ya están en Kamra (HR-426, decisión del hub).

Kamra 2.8.6 (#765) reutiliza el perfil de quien tiene ese teléfono y ese nombre y ya no le cambia el correo: lo protege
de quien conozca el teléfono y el nombre de otro. Pero nuestros correos al huésped (confirmación, cancelación, pago)
salen al correo del perfil, así que el de ESTA reserva se iría al viejo, o al de relevo de Booking o Expedia de quien
vino por una plataforma y ahora vuelve directo.

Regla (`kamra_public_booking_guest`, que kamra.public_api.book llama antes de crear la reserva):
- sin correo escrito, sin teléfono legible, con el teléfono en la lista negra o sin perfil con ese teléfono y ese
  nombre: decide Kamra (None);
- un perfil con ese teléfono, ese nombre y el mismo correo (sin distinguir mayúsculas): ese;
- si no, uno con ese teléfono y ese nombre y sin correo: ese (Kamra le pone el escrito);
- si todos tienen otro correo: un perfil NUEVO con el nombre y el teléfono; el existente no se toca.
"""

from __future__ import annotations

import frappe


def guest_for_web_booking(property: str, guest_name: str, phone: str | None = None,
                          email: str | None = None, **_ignored) -> str | None:
	typed = (email or "").strip().casefold()
	name = (guest_name or "").strip()
	if not typed or not name or not (phone or "").strip():
		return None
	from kamra import phone as phone_mod
	from kamra.api import _blacklisted_by_phone

	stored, problem = phone_mod.for_property(phone.strip(), property)
	if not stored or _blacklisted_by_phone(phone, property):
		return None  # Kamra: un número ilegible no casa con nadie; uno de la lista negra recibe su rechazo
	same = frappe.get_all("Guest", filters={"phone": phone_mod.matching(phone.strip(), property), "full_name": name},
	                      fields=["name", "email"], order_by="creation asc")
	if not same:
		return None
	for g in same:
		if (g.email or "").strip().casefold() == typed:
			return g.name
	for g in same:
		if not (g.email or "").strip():
			return g.name
	parts = name.split(" ", 1)
	from kamra.localization import likely_nationality, pack_for

	nationality = likely_nationality(pack_for(property))
	guest = frappe.get_doc({"doctype": "Guest", "first_name": parts[0],
	                        "last_name": parts[1] if len(parts) > 1 else "",
	                        "phone": stored, "nationality": nationality or None}).insert(ignore_permissions=True)
	phone_mod.flag(problem, "Guest", guest.name, property, "a booking")
	return guest.name
