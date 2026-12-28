"""Lo que sabe el conserje (HR-393): al conserje solo va lo APROBADO de «Lo que sabe la IA» y aprobarlo le reenvía los
ajustes; la siembra literal nace Pendiente y corre una vez; lo que contesta recepción queda como propuesta con la
campana, sin datos del huésped; y el parche pasa el texto viejo de los ajustes a la lista. Contra Kamra de verdad, el
conserje falso de test_conserje y `context` falso: 0 $ y sin red. Nombres y números, inventados.

Lo corre `bench run-tests --module kamra_uy.tests.test_conserje_knowledge` (en el gate, HR_GATE_MODULES).
"""

import json
from unittest.mock import patch

import frappe

from kamra import assistant_conversations as ac
from kamra import assistant_knowledge as ak
from kamra_uy.conserje import knowledge, outbox, settings
from kamra_uy.patches.v1_0 import conocimiento_a_preguntas, iva_del_asistente_en_el_check_in
from kamra_uy.tests.test_conserje import PROP, ConserjeCase

KEY = f"settings:{PROP}"
NUMBER = "+59899000393"


class KnowledgeCase(ConserjeCase):
	def setUp(self):
		super().setUp()
		frappe.db.delete(ak.DT, {"property": PROP})
		settings.ensure(PROP)
		outbox.deliver(KEY)  # los ajustes de partida, ya enviados

	def entry(self, question: str, answer: str, status: str = "Proposed") -> str:
		return frappe.get_doc({"doctype": ak.DT, "property": PROP, "question": question, "answer": answer,
		                       "status": status}).insert(ignore_permissions=True).name

	def approve(self, name: str) -> None:
		doc = frappe.get_doc(ak.DT, name)
		doc.status = "Approved"
		doc.save()

	def queued(self) -> str:
		return self.row(KEY).status

	def knowledge(self) -> str:
		return settings.build(PROP)["knowledge"]


class SendTestCase(KnowledgeCase):
	def test_only_the_approved_reach_the_conserje_and_approving_queues_the_settings(self):
		self.assertEqual(self.queued(), "Sent")
		first = self.entry("¿Hay cochera?", "Sí, sin cargo.")
		self.entry("¿Aceptan mascotas?", "No.", status="Discarded")
		self.entry("¿A qué hora es el desayuno?", "")
		self.assertEqual(self.queued(), "Sent")  # una Pendiente no manda nada
		self.assertEqual(self.knowledge(), "")
		self.approve(first)
		self.assertEqual(self.queued(), "Pending")
		second = self.entry("Estacionamiento", "En la calle.", status="Approved")
		self.assertEqual(frappe.db.get_value(ak.DT, second, "status"), "Approved")
		self.assertEqual(self.knowledge(), "## ¿Hay cochera?\nSí, sin cargo.\n\n## Estacionamiento\nEn la calle.")
		outbox.deliver(KEY)
		self.assertEqual(self.fake.sent("/settings")[-1]["json"]["knowledge"], self.knowledge())


class SeedTestCase(KnowledgeCase):
	def test_the_seed_is_proposed_once_and_approve_takes_only_the_answered(self):
		items = json.loads(knowledge.SEED.read_text(encoding="utf-8"))
		empty = sum(1 for i in items if not i["answer"])
		self.assertEqual(knowledge.seed(PROP), {"creadas": len(items), "ya_estaban": 0})
		rows = frappe.get_all(ak.DT, filters={"property": PROP}, fields=["status", "source", "answer", "reference"])
		self.assertEqual({(r.status, r.source) for r in rows}, {("Proposed", "Seed")})
		self.assertEqual(sum(1 for r in rows if not r.answer), empty)
		self.assertEqual(self.queued(), "Sent")
		self.assertEqual(self.knowledge(), "")
		# la segunda vez, nada; con force, solo lo que falte
		self.assertEqual(knowledge.seed(PROP)["sembrado"], "ya")
		gone = frappe.db.get_value(ak.DT, {"property": PROP, "reference": items[0]["reference"]}, "name")
		frappe.delete_doc(ak.DT, gone)
		self.assertEqual(knowledge.seed(PROP, force=1), {"creadas": 1, "ya_estaban": len(items) - 1})
		# la revisión de HR-397 deja pendiente lo que lleve contactos que no son del hotel: aquí, los de la siembra lo son
		frappe.db.set_value("Property", PROP, "email", "reservas@hotelrooseveltpunta.com")
		frappe.db.set_value(outbox.SETTINGS, PROP, "hotel_phones_extra", "+598 9370 0402")
		self.assertEqual(knowledge.approve(PROP), {"aprobadas": len(items) - empty, "sin_respuesta": empty,
		                                           "para_revisar": 0})
		text = self.knowledge()
		self.assertIn(f"## {items[0]['question']}\n{items[0]['answer']}", text)
		for i in items:
			if not i["answer"]:
				self.assertNotIn(i["question"], text)
		self.assertEqual(self.queued(), "Pending")


def _context(messages):
	return lambda property, channel, conversation: {"conversation": {}, "messages": messages, "reservation": None}


class StaffAnswerTestCase(KnowledgeCase):
	def body(self, **kw) -> dict:
		return {"property": PROP, "channel": "whatsapp", "conversation": NUMBER, "provider": "WhatsApp",
		        "missing": "Falta: horario del desayuno: hay un borrador.", "source": "kamra", "at": "2026-12-01T10:00:00-03:00",
		        "text": "", **kw}

	def proposals(self):
		return frappe.get_all(ak.DT, filters={"property": PROP, "source": "Staff answer"},
		                      fields=["name", "question", "answer", "status", "conversation"])

	def test_what_the_desk_answered_becomes_a_proposal_with_the_bell(self):
		messages = [
			{"sender": "guest", "by": None, "text": "¿A qué hora es el desayuno?"},
			{"sender": "property", "by": "assistant", "text": "Lo consulto con recepción."},
			{"sender": "property", "by": "staff", "text": "De 7 a 10."},
			{"sender": "property", "by": "staff", "text": "En el comedor."},
		]
		with patch.object(ac.context, "__wrapped__", side_effect=_context(messages)):
			knowledge.propose_from_staff(self.body())
			knowledge.propose_from_staff(self.body())  # repetido: no duplica
		(row,) = self.proposals()
		self.assertEqual((row.question, row.answer, row.status), (
			"horario del desayuno", "De 7 a 10.\n\nEn el comedor.", "Proposed"))
		self.assertEqual(row.conversation, ac.row_name(PROP, "whatsapp", NUMBER))
		bells = frappe.get_all("Kamra Notification", filters={"reference_name": row.name},
		                       fields=["subject", "module", "route"])
		self.assertEqual([(b.subject, b.module, b.route) for b in bells],
		                 [(knowledge.BELL, "front-desk", "/settings/assistant-knowledge")])
		self.assertNotIn("99000393", knowledge.BELL)
		self.assertEqual(self.knowledge(), "")
		self.assertEqual(self.queued(), "Sent")

	def test_what_the_code_held_back_is_not_knowledge(self):
		# la guarda del conserje y «sin detalle»: los pone el código, no el modelo; ni propuesta, ni campana, ni log
		logs = frappe.db.count("Error Log", {"method": "Conserje: propuesta de recepción"})
		for missing in ("Falta: revisar la respuesta (ofrecía pasar con recepción): hay un borrador.",
		                "Falta: revisar la respuesta (ofrecía pasar con recepción).",
		                "Falta: sin detalle: hay un borrador.", "Falta: sin detalle"):
			knowledge.propose_from_staff(self.body(missing=missing, text="Sí, claro."))
		self.assertEqual(self.proposals(), [])
		self.assertEqual(frappe.db.count("Kamra Notification", {"subject": knowledge.BELL}), 0)
		self.assertEqual(frappe.db.count("Error Log", {"method": "Conserje: propuesta de recepción"}), logs)

	def test_the_hooks_text_wins_and_the_cap_stops_it(self):
		# lo que contestó recepción llega en el gancho: no se relee la conversación
		with patch.object(ac.context, "__wrapped__", side_effect=AssertionError("no hacía falta")):
			knowledge.propose_from_staff(self.body(missing="¿Hay caja fuerte?", text="  Sí, en recepción.  "))
		(row,) = self.proposals()
		self.assertEqual((row.question, row.answer), ("¿Hay caja fuerte?", "Sí, en recepción."))
		with patch.object(ak, "open_staff_proposals", return_value=ak.MAX_OPEN_STAFF):
			knowledge.propose_from_staff(self.body(missing="¿Se puede fumar?", text="No."))
		self.assertEqual(len(self.proposals()), 1)

	def test_the_hook_only_queues_with_conserje_settings(self):
		knowledge.on_staff_answer(self.body())
		self.enqueue.assert_any_call("kamra_uy.conserje.knowledge.propose_from_staff", queue="short",
		                             body=self.body())
		self.enqueue.reset_mock()
		knowledge.on_staff_answer(self.body(property="Otra propiedad sin ajustes"))
		self.enqueue.assert_not_called()


class PatchTestCase(KnowledgeCase):
	def test_the_old_knowledge_becomes_one_approved_general_entry(self):
		old = "El desayuno se sirve de 8 a 11.\n\nHay sombrillas en recepción."
		frappe.db.set_value(outbox.SETTINGS, PROP, "knowledge", old)
		conocimiento_a_preguntas.execute()
		conocimiento_a_preguntas.execute()
		rows = frappe.get_all(ak.DT, filters={"property": PROP}, fields=["question", "answer", "status", "source"])
		self.assertEqual([(r.question, r.answer, r.status, r.source) for r in rows],
		                 [("General", old, "Approved", "Previous")])
		self.assertFalse(frappe.db.get_value(outbox.SETTINGS, PROP, "knowledge"))
		self.assertEqual(self.knowledge(), f"## General\n{old}")

	def test_the_vat_answer_already_seeded_changes_unless_the_hotel_edited_it(self):
		# 84E: la siembra no vuelve a correr; el parche cambia la que sigue literal y conserva su estado
		parche = iva_del_asistente_en_el_check_in
		knowledge.seed(PROP)
		name = frappe.db.get_value(ak.DT, {"property": PROP, "reference": parche.REFERENCE})
		nuevo = frappe.db.get_value(ak.DT, name, "answer")
		self.assertIn("se paga al hacer el check-in", nuevo)
		frappe.db.set_value(ak.DT, name, {"answer": parche.ANTES, "status": "Approved"})
		outbox.deliver(KEY)
		parche.execute()
		self.assertEqual(frappe.db.get_value(ak.DT, name, ["answer", "status"]), (nuevo, "Approved"))
		self.assertEqual(self.queued(), "Pending")  # y el conserje la recibe
		self.assertIn(nuevo, self.knowledge())
		a_mano = parche.ANTES + " Consúltanos."
		frappe.db.set_value(ak.DT, name, "answer", a_mano)
		parche.execute()
		self.assertEqual(frappe.db.get_value(ak.DT, name, "answer"), a_mano)
