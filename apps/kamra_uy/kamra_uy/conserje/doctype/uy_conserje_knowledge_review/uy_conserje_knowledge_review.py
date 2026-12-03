# Copyright (c) 2026, Hotel Roosevelt
# License: AGPL-3.0. See license.txt

from frappe.model.document import Document


class UYConserjeKnowledgeReview(Document):
	"""La revisión de una ficha de «Lo que sabe la IA» (HR-397). La escribe kamra_uy.conserje.knowledge al guardar la
	ficha; a mano solo se marca o desmarca «Revisada» (kamra_uy.conserje.knowledge.mark_reviewed)."""

	def validate(self):
		from kamra_uy.conserje.knowledge import mark_reviewed

		mark_reviewed(self)
