"""84E (el fundador, 28-12): lo que sabe la IA decía a todos que el 10 % de IVA se paga «al momento de la reserva», y a quien
reservó por una plataforma se le cobra en el check-in. La siembra corre una sola vez por propiedad, así que cambiar la
semilla no llega a donde ya se sembró: aquí se pone el texto nuevo en las fichas sembradas que siguen con el de antes tal
cual, en el estado que tuvieran (una aprobada sigue aprobada y vuelve a mandarse al conserje). La que el hotel haya
cambiado a mano no se toca. Va en [post_model_sync].
"""

from __future__ import annotations

import frappe

from kamra_uy.conserje import knowledge

REFERENCE = "web/content/es/condiciones.md:70"
ANTES = ("Los huéspedes con documento uruguayo deberán abonar el 10% de IVA adicional al momento de la reserva por las noches "
         "entre el 16 de noviembre y Semana de Turismo.")


def execute() -> None:
	(ahora,) = (e["answer"] for e in knowledge._entries() if e["reference"] == REFERENCE)
	for row in frappe.get_all(knowledge.KDT, filters={"reference": REFERENCE}, fields=["name", "answer"]):
		if (row.answer or "").strip() != ANTES:
			continue
		doc = frappe.get_doc(knowledge.KDT, row.name)
		doc.answer = ahora
		doc.save(ignore_permissions=True)
