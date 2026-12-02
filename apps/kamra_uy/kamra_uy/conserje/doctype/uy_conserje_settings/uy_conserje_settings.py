# Copyright (c) 2026, Hotel Roosevelt
# License: AGPL-3.0. See license.txt

from frappe.model.document import Document


class UYConserjeSettings(Document):
	"""Los ajustes del conserje de una propiedad (HR-386). La validación y el envío van por hooks.py (doc_events):
	kamra_uy.conserje.settings.validate y kamra_uy.conserje.outbox.on_settings_update."""
