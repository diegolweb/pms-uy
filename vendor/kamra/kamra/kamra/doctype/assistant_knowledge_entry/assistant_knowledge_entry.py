# What the guest-messages assistant may know about the hotel
# (kamra.assistant_knowledge): a question or topic and its answer. Only
# Approved entries with an answer reach the assistant. The rules live here,
# in the controller, so Desk and /api/resource cannot skip them: approving
# needs the approve_knowledge permission, an answer, room under the 60,000
# characters of approved text, and - for an answer that came from a guest
# conversation - none of that guest's name, number, email, booking or document.

import frappe
from frappe.model.document import Document
from frappe.utils import now_datetime


class AssistantKnowledgeEntry(Document):
	def validate(self):
		from kamra import assistant_knowledge as ak

		msg = ak.MESSAGES
		self.question = (self.question or "").strip()
		self.answer = (self.answer or "").strip()
		if not self.question:
			frappe.throw(msg["question_required"])
		if len(self.question) > ak.MAX_QUESTION:
			frappe.throw(msg["question_long"])
		if len(self.answer) > ak.MAX_ANSWER:
			frappe.throw(msg["answer_long"])
		if self.status not in ak.STATUSES:
			self.status = "Proposed"
		if self.source == "Staff answer" and self.is_new():
			# what the desk answered is a proposal, whoever inserts it
			self.status = "Proposed"

		before = None if self.is_new() else self.get_doc_before_save()
		was_approved = bool(before and before.status == "Approved")
		changed = bool(before and (before.question != self.question or before.answer != self.answer))

		if self.status == "Approved" and (not was_approved or changed):
			if not ak.can_approve():
				if not was_approved:
					frappe.throw(msg["may_not_approve"], frappe.PermissionError)
				# someone who may edit but not approve changed an approved text
				self.status = "Proposed"
				frappe.msgprint(msg["pending_again"])
			else:
				if not self.answer:
					frappe.throw(msg["no_answer"])
				over = len(ak.approved_text(self.property, include=self)) - ak.MAX_APPROVED_CHARS
				if over > 0:
					frappe.throw(msg["over_limit"].format(over))
				kind = ak.guest_data_in(self.conversation, f"{self.question}\n{self.answer}")
				if kind:
					frappe.throw(msg[f"guest_{kind}"])
				self.approved_by = frappe.session.user
				self.approved_at = now_datetime()
		if self.status != "Approved":
			self.approved_by = None
			self.approved_at = None

	def on_trash(self):
		from kamra import assistant_knowledge as ak

		if self.status == "Approved" and not ak.can_approve():
			frappe.throw(ak.MESSAGES["may_not_delete"], frappe.PermissionError)
