"""Lo que sabe el conserje del hotel (HR-393, D-S393-1): la lista de preguntas y respuestas de Kamra (`Assistant
Knowledge Entry`, Ajustes → Lo que sabe la IA en la app), de la que al conserje solo va lo APROBADO
(`settings.build` → `kamra.assistant_knowledge.approved_text`).

- `seed`: la siembra de una propiedad desde lo que el hotel ya publica (`semilla/conocimiento-es.json`, literal de
  web/content y de la frase aprobada de la factura) y las preguntas que la web no contesta, vacías. Todo nace Pendiente:
  el conserje no lo ve hasta que alguien con `approve_knowledge` lo aprueba. Una vez por propiedad
  (`UY Conserje Settings.knowledge_seeded_at`, D-S393-9); con `force=1`, solo repone lo que falte por referencia.
- `approve`: el comando del fundador en dev (`bench execute`): aprueba lo sembrado que tiene respuesta.
- `on_staff_answer` / `propose_from_staff`: el gancho `kamra_on_staff_answer` de Kamra (HR-391): cuando recepción
  contesta una conversación que el conserje pasó por falta de información, lo que contestó queda como propuesta
  Pendiente (origen «Recepción») con la campana a recepción. Nada del huésped en los logs ni en la campana; la guarda de
  sus datos al aprobar la pone Kamra.
- `on_entry_change`: aprobar, editar lo aprobado o quitarlo empuja los ajustes al conserje (la cola de HR-386).
"""

from __future__ import annotations

import json
from pathlib import Path

import frappe
from frappe.utils import cint, now_datetime

from kamra_uy.conserje import client

SEED = Path(__file__).parent / "semilla" / "conocimiento-es.json"
KDT = "Assistant Knowledge Entry"
SETTINGS = "UY Conserje Settings"
ROUTE = "/settings/assistant-knowledge"
# provisional, a la tanda de textos del fundador; sin nada del huésped
BELL = "Recepción contestó algo que la IA no sabía: revisa la propuesta en Ajustes → Lo que sabe la IA"


def _entries() -> list[dict]:
	return json.loads(SEED.read_text(encoding="utf-8"))


def seed(property: str, force: int = 0) -> dict:
	"""`bench --site … execute kamra_uy.conserje.knowledge.seed --kwargs "{'property': '…'}"` (HR-395 en dev; en
	producción, solo con el OK del fundador)."""
	if not frappe.db.exists(SETTINGS, property):
		frappe.throw(f"{property} no tiene UY Conserje Settings: créalos antes (settings.ensure).")
	seeded_at = frappe.db.get_value(SETTINGS, property, "knowledge_seeded_at")
	if seeded_at and not cint(force):
		return {"sembrado": "ya", "el": str(seeded_at)}
	have = set(frappe.get_all(KDT, filters={"property": property}, pluck="reference"))
	created = present = 0
	for item in _entries():
		if item["reference"] in have:
			present += 1
			continue
		frappe.get_doc({"doctype": KDT, "property": property, "question": item["question"],
		                "answer": item["answer"], "status": "Proposed", "source": "Seed",
		                "reference": item["reference"]}).insert(ignore_permissions=True)
		have.add(item["reference"])
		created += 1
	frappe.db.set_value(SETTINGS, property, "knowledge_seeded_at", now_datetime(), update_modified=False)
	return {"creadas": created, "ya_estaban": present}


def _refs(refs) -> list[str] | None:
	if refs in (None, "", "all"):
		return None
	if isinstance(refs, str):
		try:
			refs = json.loads(refs)
		except ValueError:
			refs = [r.strip() for r in refs.split(",")]
	if isinstance(refs, str):
		refs = [refs]
	return [str(r) for r in refs if r]


def approve(property: str, refs="all") -> dict:
	"""`bench execute`: aprueba las entradas sembradas y pendientes de la propiedad que tienen respuesta (todas, o las
	de `refs`: lista, JSON o separadas por comas). Las sin respuesta quedan pendientes. Como Administrator."""
	wanted = _refs(refs)
	user = frappe.session.user
	frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- el comando del fundador en dev, desde bench
	try:
		approved = empty = 0
		for row in frappe.get_all(KDT, filters={"property": property, "source": "Seed", "status": "Proposed"},
		                          fields=["name", "answer", "reference"], order_by="creation asc, name asc"):
			if wanted is not None and row.reference not in wanted:
				continue
			if not (row.answer or "").strip():
				empty += 1
				continue
			doc = frappe.get_doc(KDT, row.name)
			doc.status = "Approved"
			doc.save()
			approved += 1
	finally:
		frappe.set_user(user)  # nosemgrep: frappe-setuser -- vuelve a quien llamó
	return {"aprobadas": approved, "sin_respuesta": empty}


# ---------------------------------------------------------------------------
# Lo que contestó recepción
# ---------------------------------------------------------------------------


def on_staff_answer(body: dict) -> None:
	"""kamra_on_staff_answer (HR-391): tras el commit de Kamra, una vez por retención «falta información». Nunca lanza:
	el trabajo va a la cola corta y lo que falle queda en Error Log sin datos."""
	try:
		property = (body or {}).get("property")
		if not property or not frappe.db.exists(SETTINGS, property):
			return
		frappe.enqueue("kamra_uy.conserje.knowledge.propose_from_staff", queue="short", body=body)
	except Exception as exc:
		frappe.log_error(title="Conserje: propuesta de recepción no encolada", message=type(exc).__name__)


def _cut_words(text: str, limit: int) -> str:
	text = " ".join(str(text or "").split())
	if len(text) <= limit:
		return text
	cut = text[:limit + 1]
	space = cut.rfind(" ")
	return (cut[:space] if space > 0 else text[:limit]).rstrip()


# El resumen de una retención por falta de información, tal cual lo arma el conserje (services/conserje/src/turn/
# turn.ts:293/347/539): «Falta: <missing>» y, al pasarla, «: hay un borrador.» si dejó uno para recepción o «.» si no.
MISSING_PREFIX = "Falta:"
DRAFT_SUFFIX = ": hay un borrador."
# Lo que pone el código y no el modelo: no es algo que la IA no supiera, no es conocimiento.
NOT_KNOWLEDGE = frozenset({"sin detalle", "revisar la respuesta (ofrecía pasar con recepción)"})


def _missing_question(summary: str) -> str | None:
	"""La pregunta que faltaba, sin el envoltorio de la retención; None si es un resumen del código (no se propone)."""
	text = str(summary or "").strip()
	if text.startswith(MISSING_PREFIX):
		text = text[len(MISSING_PREFIX):]
	if text.endswith(DRAFT_SUFFIX):
		text = text[:-len(DRAFT_SUFFIX)]
	elif text.endswith("."):
		text = text[:-1]
	text = text.strip()
	return None if text in NOT_KNOWLEDGE else text


def _staff_block(property: str, channel: str, conversation: str) -> str:
	"""El último bloque seguido de mensajes de recepción de la conversación (Kamra, sin el permiso del asistente: es un
	camino del sistema que nace del gancho de Kamra)."""
	from kamra.assistant_conversations import context

	data = context.__wrapped__(property, channel, conversation)
	block = []
	for m in reversed(data.get("messages") or []):
		if m.get("sender") != "property" or m.get("by") != "staff":
			break
		if (text := str(m.get("text") or "").strip()):
			block.append(text)
	return "\n\n".join(reversed(block))


def propose_from_staff(body: dict) -> None:
	"""La propuesta Pendiente (origen «Staff answer») con la pregunta que le faltaba al conserje (`missing`) y lo que
	contestó recepción (`text` del gancho; si Kamra no lo tiene, el último bloque de recepción de la conversación)."""
	from kamra.assistant_conversations import row_name
	from kamra.assistant_knowledge import MAX_ANSWER, MAX_OPEN_STAFF, MAX_QUESTION, open_staff_proposals
	from kamra.notifications import record

	title = "Conserje: propuesta de recepción"
	try:
		property, channel, conversation = body["property"], body["channel"], body["conversation"]
		question = _missing_question(body.get("missing") or "")
		if question is None:
			return  # la retención la puso el código (la guarda, «sin detalle»): no hay nada que aprender
		question = _cut_words(question, MAX_QUESTION)
		if not question:
			frappe.log_error(title=title, message="sin la pregunta que faltaba (missing vacío)")
			return
		answer = str(body.get("text") or "").strip()[:MAX_ANSWER]
		if not answer:
			answer = _staff_block(property, channel, conversation).strip()[:MAX_ANSWER]
		if not answer:
			frappe.log_error(title=title, message="sin respuesta de recepción en la conversación")
			return
		if open_staff_proposals(property) >= MAX_OPEN_STAFF:
			frappe.log_error(title=title, message=f"tope de {MAX_OPEN_STAFF} propuestas abiertas en {property}")
			return
		row = row_name(property, channel, conversation)
		if frappe.db.exists(KDT, {"property": property, "conversation": row, "status": "Proposed",
		                          "question": question}):
			return
		entry = frappe.get_doc({"doctype": KDT, "property": property, "question": question, "answer": answer,
		                        "status": "Proposed", "source": "Staff answer",
		                        "conversation": row}).insert(ignore_permissions=True)
		record(property, "front-desk", BELL, doctype=KDT, name=entry.name, route=ROUTE)
	except Exception as exc:
		# un fallo de Channex o de context: el tipo, nunca el texto ni el número
		frappe.log_error(title=title, message=type(exc).__name__)


# ---------------------------------------------------------------------------
# El envío al conserje
# ---------------------------------------------------------------------------


def on_entry_change(doc, method=None) -> None:
	"""Assistant Knowledge Entry.on_update / on_trash: si la entrada es o era Aprobada, los ajustes de la propiedad
	vuelven a la cola (una tanda de aprobaciones deja una sola fila Pending; el cuerpo se arma al enviar). Una
	Pendiente nueva no manda nada."""
	if not client.conf() or not frappe.db.exists(SETTINGS, doc.property):
		return
	if method == "on_trash":
		touched = doc.status == "Approved"
	else:
		before = doc.get_doc_before_save()
		touched = doc.status == "Approved" or bool(before and before.status == "Approved")
	if touched:
		from kamra_uy.conserje import outbox

		outbox._queue_settings(doc.property)
