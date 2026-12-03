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
- `on_entry_validate`: la revisión automática antes de aprobar (HR-397, S-12; las reglas, en kamra_uy.conserje.review).
  Una ficha con un enlace, un email o un teléfono que no son del hotel, una referencia de reserva o de huésped o una
  frase dirigida a la IA queda marcada (`UY Conserje Knowledge Review`) y no se aprueba hasta que se edita para
  quitarlo o alguien que puede aprobar la marca «Revisada» (`mark_reviewed`). La marca vale para ESE texto: si cambia,
  se revisa otra vez. Aprobar tal cual una ficha marcada da error; un texto nuevo marcado (editar una aprobada, crear
  una ya aprobada) no se pierde: se guarda Pendiente, con su revisión y un aviso (HR-397b).
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import frappe
from frappe import _
from frappe.utils import cint, now_datetime

from kamra_uy.conserje import client, review

SEED = Path(__file__).parent / "semilla" / "conocimiento-es.json"
KDT = "Assistant Knowledge Entry"
SETTINGS = "UY Conserje Settings"
ROUTE = "/settings/assistant-knowledge"
# provisional, a la tanda de textos del fundador; sin nada del huésped
BELL = "Recepción contestó algo que la IA no sabía: revisa la propuesta en Ajustes → Lo que sabe la IA"
BELL_FLAGGED = ("Recepción contestó algo que la IA no sabía y la propuesta tiene algo que revisar (un enlace, un email o "
                "un teléfono que no son del hotel, una orden a la IA o datos personales): mírala en Ajustes → Lo que "
                "sabe la IA")
REVIEW = "UY Conserje Knowledge Review"
# provisionales, a la tanda de textos del fundador
FOUND = {
	"link": "un enlace que no es del hotel ({0})",
	"email": "un email que no es del hotel",
	"phone": "un teléfono u otro número largo que no es del hotel (¿un documento, una tarjeta?)",
	"reference": "una referencia de una reserva o de un huésped",
	"instruction": "una frase dirigida a la IA («{0}»)",
}
REVIEW_FIRST = ("Revisa esta ficha antes de aprobarla: tiene {0}. Edítala para quitarlo o, si está bien así, márcala "
                "como «Revisada» en {1}.")
# provisional, a la tanda de textos del fundador
SAVED_PENDING = ("Guardada como Pendiente: tiene {0}. La IA no la usa hasta que la edites para quitarlo o la marques "
                 "como «Revisada» en {1} y la apruebes.")
REVIEW_ROUTE = "/app/uy-conserje-knowledge-review"
MAY_NOT_REVIEW = "Marcar una ficha como revisada necesita el permiso de aprobar lo que sabe la IA."
MAX_SHOWN = 3  # dominios o frases por tipo en el aviso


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
		approved = empty = flagged = 0
		for row in frappe.get_all(KDT, filters={"property": property, "source": "Seed", "status": "Proposed"},
		                          fields=["name", "answer", "reference"], order_by="creation asc, name asc"):
			if wanted is not None and row.reference not in wanted:
				continue
			if not (row.answer or "").strip():
				empty += 1
				continue
			doc = frappe.get_doc(KDT, row.name)
			if _unreviewed_findings(doc):
				flagged += 1  # la revisión encontró algo: queda pendiente, para verla a mano (HR-397)
				continue
			doc.status = "Approved"
			doc.save()
			approved += 1
	finally:
		frappe.set_user(user)  # nosemgrep: frappe-setuser -- vuelve a quien llamó
	return {"aprobadas": approved, "sin_respuesta": empty, "para_revisar": flagged}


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
		flagged = frappe.db.get_value(REVIEW, entry.name, "findings")
		record(property, "front-desk", BELL_FLAGGED if flagged else BELL, doctype=KDT, name=entry.name, route=ROUTE)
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
	if method == "on_trash":
		frappe.db.delete(REVIEW, {"entry": doc.name})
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


# ---------------------------------------------------------------------------
# La revisión antes de aprobar (HR-397)
# ---------------------------------------------------------------------------


def _fingerprint(question: str, answer: str) -> str:
	return hashlib.sha256(f"{question or ''}\n{answer or ''}".encode()).hexdigest()


def _findings(doc) -> list[tuple[str, str]]:
	from kamra_uy.conserje.settings import hotel_contacts

	return review.findings(f"{doc.question or ''}\n{doc.answer or ''}", hotel_contacts(doc.property))


def _reviewed(name: str, fingerprint: str) -> bool:
	row = frappe.db.get_value(REVIEW, name, ["reviewed", "text_hash"], as_dict=True)
	return bool(row and cint(row.reviewed) and row.text_hash == fingerprint)


def _unreviewed_findings(doc) -> list[tuple[str, str]]:
	"""Lo que la revisión encuentra en la ficha, salvo que alguien que puede aprobar ya la revisó así."""
	if _reviewed(doc.name, _fingerprint(doc.question, doc.answer)):
		return []
	return _findings(doc)


def review_message(found: list[tuple[str, str]], template: str = REVIEW_FIRST) -> str:
	parts = []
	for kind in review.KINDS:
		details = [detail for k, detail in found if k == kind]
		if not details:
			continue
		if kind in ("link", "instruction"):
			parts.append(_(FOUND[kind]).format(", ".join(details[:MAX_SHOWN])))
		else:
			parts.append(_(FOUND[kind]))
	listed = parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + " " + _("y") + " " + parts[-1]
	return _(template).format(listed, REVIEW_ROUTE)


def on_entry_validate(doc, method=None) -> None:
	"""Assistant Knowledge Entry.validate, tras el controlador de Kamra: marca lo que la revisión encuentre y no deja
	aprobada una ficha marcada que nadie que pueda aprobar marcó «Revisada» tal cual está. Aprobar tal cual una
	Pendiente marcada da error (su revisión ya existe); un texto nuevo (editar una aprobada, o crearla aprobada) se
	guarda Pendiente, con su revisión y el aviso, para que se pueda marcar «Revisada» ESE texto y aprobarlo. Solo en
	una propiedad con el conserje (UY Conserje Settings)."""
	if not doc.property or not frappe.db.exists(SETTINGS, doc.property):
		return
	before = None if doc.is_new() else doc.get_doc_before_save()
	edited = bool(before and (before.question != doc.question or before.answer != doc.answer))
	fingerprint = _fingerprint(doc.question, doc.answer)
	reviewed = _reviewed(doc.name, fingerprint)
	found = _findings(doc)
	approving = doc.status == "Approved" and (before is None or before.status != "Approved" or edited)
	if approving and found and not reviewed:
		if before is not None and not edited:
			frappe.throw(review_message(found), title=_("Revisa la ficha"))
		doc.update({"status": "Proposed", "approved_by": None, "approved_at": None})
		frappe.msgprint(review_message(found, SAVED_PENDING), title=_("Revisa la ficha"), indicator="orange")

	exists = frappe.db.exists(REVIEW, doc.name)
	if not found and not exists:
		return
	row = frappe.get_doc(REVIEW, doc.name) if exists else frappe.new_doc(REVIEW)
	row.update({"entry": doc.name, "property": doc.property, "question": doc.question,
	            "findings": review.kinds(found)})
	if row.text_hash != fingerprint:  # el texto cambió: la marca era de otro
		row.update({"reviewed": 0, "text_hash": None, "reviewed_by": None, "reviewed_at": None})
	row.flags.from_entry = True
	if exists:
		row.save(ignore_permissions=True)
	else:
		row.insert(ignore_permissions=True)


def mark_reviewed(row) -> None:
	"""UY Conserje Knowledge Review.validate: marcar o desmarcar «Revisada» a mano. Marcarla necesita poder aprobar y
	deja la huella del texto de AHORA: si la ficha cambia después, deja de valer."""
	from kamra.assistant_knowledge import can_approve

	if row.flags.from_entry or row.is_new():
		return
	before = row.get_doc_before_save()
	if before and cint(before.reviewed) == cint(row.reviewed):
		return
	if not cint(row.reviewed):
		row.update({"text_hash": None, "reviewed_by": None, "reviewed_at": None})
		return
	if not can_approve():
		frappe.throw(_(MAY_NOT_REVIEW), frappe.PermissionError)
	entry = frappe.db.get_value(KDT, row.entry, ["question", "answer"], as_dict=True)
	if not entry:
		frappe.throw(_("La ficha ya no existe."))
	row.update({"text_hash": _fingerprint(entry.question, entry.answer), "reviewed_by": frappe.session.user,
	            "reviewed_at": now_datetime()})


def prune_reviews() -> None:
	"""Las revisiones de fichas que ya no están (la supresión de un huésped las borra sin ganchos). Y las versiones
	que guardó el historial de este doctype antes de HR-397b, que copiaban la pregunta: ya no lo lleva."""
	frappe.db.delete("Version", {"ref_doctype": REVIEW})
	names = frappe.get_all(REVIEW, pluck="name")
	if not names:
		return
	alive = set(frappe.get_all(KDT, filters={"name": ("in", names)}, pluck="name"))
	for name in names:
		if name not in alive:
			frappe.db.delete(REVIEW, {"name": name})
