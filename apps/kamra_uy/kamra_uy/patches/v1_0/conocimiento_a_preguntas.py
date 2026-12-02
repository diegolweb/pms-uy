"""HR-393: el conocimiento del conserje pasa del campo `UY Conserje Settings.knowledge` (texto libre, HR-386) a la lista de
preguntas de Kamra (`Assistant Knowledge Entry`, Ajustes → Lo que sabe la IA). Lo que hubiera escrito ya lo aprobó quien
lo escribió: entra Aprobado, origen «Previous», con la pregunta «General» y el texto TAL CUAL (si pasa de 4.000
caracteres, en trozos por párrafo: «General (1)», «General (2)»…), y el campo queda vacío. Idempotente: con el campo
vacío no hace nada. En dev está vacío y producción no tiene ajustes: lo normal es que no haga nada. Va en
[post_model_sync] de patches.txt (necesita el doctype de Kamra ya sincronizado).
"""

from __future__ import annotations

import frappe

SETTINGS = "UY Conserje Settings"
KDT = "Assistant Knowledge Entry"
MAX_ANSWER = 4000


def chunks(text: str, limit: int = MAX_ANSWER) -> list[str]:
	"""Trozos de como mucho `limit` caracteres, cortados entre párrafos (un párrafo más largo, por caracteres)."""
	out, current = [], ""
	for paragraph in text.split("\n\n"):
		while len(paragraph) > limit:
			if current:
				out.append(current)
				current = ""
			out.append(paragraph[:limit])
			paragraph = paragraph[limit:]
		joined = f"{current}\n\n{paragraph}" if current else paragraph
		if len(joined) <= limit:
			current = joined
		else:
			out.append(current)
			current = paragraph
	if current.strip():
		out.append(current)
	return [c for c in out if c.strip()]


def execute() -> None:
	if not frappe.db.table_exists(KDT) or not frappe.db.has_column(SETTINGS, "knowledge"):
		return
	for row in frappe.get_all(SETTINGS, fields=["name", "property", "knowledge"]):
		text = (row.knowledge or "").strip()
		if not text:
			continue
		parts = chunks(text)
		for i, part in enumerate(parts, start=1):
			question = "General" if len(parts) == 1 else f"General ({i})"
			frappe.get_doc({"doctype": KDT, "property": row.property, "question": question, "answer": part,
			                "status": "Approved", "source": "Previous"}).insert(ignore_permissions=True)
		frappe.db.set_value(SETTINGS, row.name, "knowledge", "", update_modified=False)
