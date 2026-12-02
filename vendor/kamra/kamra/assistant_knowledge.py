"""What the guest-messages assistant may know about the hotel (HR-393).

A property's questions or topics with their answers, kept in Assistant
Knowledge Entry and edited in the app (Settings -> AI assistant knowledge).
Each one is Proposed, Approved or Discarded; only the Approved ones with an
answer reach the assistant (approved_text), and approving needs the
approve_knowledge permission (Hotel Admin by default; the controller
enforces it, so Desk and /api/resource follow the same rule).

An entry may come from what the desk answered in a guest conversation (an
app of the site proposes it through the kamra_on_staff_answer hook). It
keeps the conversation's internal name only, can never be approved while it
carries that guest's name, number, email, booking or document, and goes
when the guest is erased (on_erase_guest).
"""

from __future__ import annotations

import json
import re
import unicodedata

import frappe

from kamra.authz import require_perm

DT = "Assistant Knowledge Entry"
CONVERSATION_DT = "Assistant Conversation"
MAX_QUESTION, MAX_ANSWER, MAX_APPROVED_CHARS, MAX_OPEN_STAFF = 300, 4000, 60000, 200
STATUSES = ("Proposed", "Approved", "Discarded")
# The rule messages, in English like the rest of Kamra's server. Constant
# texts (the app's screen shows each one in the user's language, keyed on
# this English), and never the guest's data - only which kind of it.
MESSAGES = {
	"question_required": "Write the question or topic.",
	"question_long": "The question or topic may be at most 300 characters.",
	"answer_long": "The answer may be at most 4,000 characters.",
	"may_not_approve": "You may not approve: it needs the approve_knowledge permission.",
	"may_not_delete": "You may not delete an approved entry: it needs the approve_knowledge permission.",
	"pending_again": "The text changed, so it is pending again until someone allowed to approves it.",
	"no_answer": "An entry without an answer cannot be approved.",
	"over_limit": "The approved text would pass 60,000 characters by {0}: shorten or discard something first.",
	"guest_name": "This text has the guest's name: take it out before approving.",
	"guest_phone": "This text has the guest's phone number: take it out before approving.",
	"guest_email": "This text has the guest's email: take it out before approving.",
	"guest_booking": "This text has the guest's booking: take it out before approving.",
	"guest_document": "This text has the guest's document number: take it out before approving.",
	"not_found": "Knowledge entry not found.",
	"bad_status": "Unknown status.",
}
_FIELDS = ["name", "question", "answer", "status", "source", "reference", "conversation",
           "approved_by", "approved_at", "modified", "creation"]

# a number written with spaces, dashes or dots inside: "099 123 456", "4.123.456-7"
_NUMBER = re.compile(r"\d(?:[\d .\-]*\d)?")
_MIN_DIGITS = 6
_MIN_NAME = 3


# ---------------------------------------------------------------------------
# What reaches the assistant
# ---------------------------------------------------------------------------


def can_approve() -> bool:
	"""May the session user approve? Administrator always may."""
	return bool(frappe.has_permission(DT, "approve_knowledge", ignore_share_permissions=True))


def _block(question: str, answer: str) -> str:
	return f"## {question}\n{answer}"


def approved_text(property: str, include=None) -> str:
	"""The Approved entries with an answer, oldest first, as "## <question>
	\\n<answer>" blocks joined by a blank line. `include` is an entry not yet
	saved that counts as saved (to measure the limit before approving it)."""
	rows = frappe.get_all(DT, filters={"property": property, "status": "Approved"},
	                      fields=["name", "question", "answer", "creation"],
	                      order_by="creation asc, name asc")
	if include is not None:
		rows = [r for r in rows if r.name != include.name]
		if include.status == "Approved":
			rows.append(frappe._dict(name=include.name or "", question=include.question,
			                         answer=include.answer, creation=include.creation))
			rows.sort(key=lambda r: (str(r.creation or "9999"), r.name or ""))
	return "\n\n".join(_block((r.question or "").strip(), (r.answer or "").strip())
	                   for r in rows if (r.answer or "").strip())


def open_staff_proposals(property: str) -> int:
	"""Proposals from the desk's answers still waiting for a decision."""
	return frappe.db.count(DT, {"property": property, "status": "Proposed", "source": "Staff answer"})


# ---------------------------------------------------------------------------
# The guest's data in an answer
# ---------------------------------------------------------------------------


def _norm(text: str) -> str:
	text = unicodedata.normalize("NFKD", str(text or "").lower())
	return "".join(c for c in text if not unicodedata.combining(c))


def _digits(value) -> str:
	return re.sub(r"\D", "", str(value or "")).lstrip("0")


def _same_number(found: str, secret: str) -> bool:
	"""One is the tail of the other, at least six digits long."""
	short, long_ = sorted((found, secret), key=len)
	return len(short) >= _MIN_DIGITS and long_.endswith(short)


def guest_data_in(conversation: str | None, text: str) -> str | None:
	"""Which kind of the conversation's guest data `text` carries - "name",
	"phone", "email", "booking" or "document" - or None. Never the data
	itself. No conversation, or one already deleted: nothing to compare."""
	if not conversation:
		return None
	row = frappe.db.get_value(CONVERSATION_DT, conversation,
	                          ["channel", "conversation", "reservation", "guest"], as_dict=True)
	if not row:
		return None
	guest_name = row.guest
	if not guest_name and row.reservation:
		guest_name = frappe.db.get_value("Reservation", row.reservation, "guest")
	guest = frappe._dict()
	if guest_name:
		guest = frappe.db.get_value(
			"Guest", guest_name,
			["first_name", "last_name", "full_name", "phone", "email", "id_number"],
			as_dict=True) or frappe._dict()

	plain = _norm(text)
	words = set(re.findall(r"[^\W\d_]+", plain))
	for value in (guest.first_name, guest.last_name, guest.full_name):
		for word in re.findall(r"[^\W\d_]+", _norm(value)):
			if len(word) >= _MIN_NAME and word in words:
				return "name"
	if guest.email and _norm(guest.email).strip() in plain:
		return "email"
	if row.reservation and _norm(row.reservation) in plain:
		return "booking"
	numbers = [_digits(m) for m in _NUMBER.findall(plain)]
	numbers = [n for n in numbers if len(n) >= _MIN_DIGITS]
	secrets = [("phone", _digits(guest.phone)),
	           ("phone", _digits(row.conversation) if row.channel == "whatsapp" else ""),
	           ("document", _digits(guest.id_number))]
	for kind, secret in secrets:
		if secret and any(_same_number(n, secret) for n in numbers):
			return kind
	return None


# ---------------------------------------------------------------------------
# The app's screen
# ---------------------------------------------------------------------------


def _own(property: str, name: str):
	"""The entry, if it is this property's; otherwise not found."""
	if not name or frappe.db.get_value(DT, name, "property") != property:
		frappe.throw(MESSAGES["not_found"], frappe.DoesNotExistError)
	return frappe.get_doc(DT, name)


def _out(row) -> dict:
	return {
		"name": row.name, "question": row.question or "", "answer": row.answer or "",
		"status": row.status, "source": row.source, "reference": row.reference or "",
		"from_conversation": bool(row.conversation),
		"approved_by": row.approved_by, "approved_at": str(row.approved_at) if row.approved_at else None,
		"modified": str(row.modified) if row.modified else None,
	}


@frappe.whitelist()
@require_perm(DT, "read")
def entries(property: str) -> dict:
	"""Every entry of the property, oldest first, with how much of the
	approved-text limit is used and whether the user may approve. Which
	conversation an entry came from stays on the server (a yes/no only)."""
	rows = frappe.get_all(DT, filters={"property": property}, fields=_FIELDS,
	                      order_by="creation asc, name asc")
	return {
		"entries": [_out(r) for r in rows],
		"approved_chars": len(approved_text(property)),
		"max_chars": MAX_APPROVED_CHARS,
		"can_approve": can_approve(),
	}


@frappe.whitelist(methods=["POST"])
@require_perm(DT, "write")
def save(property: str, question: str, answer: str = "", name: str | None = None) -> dict:
	"""Add a question (Proposed, by hand) or change one's text."""
	if name:
		doc = _own(property, name)
		doc.question, doc.answer = question, answer or ""
		doc.save()
	else:
		doc = frappe.get_doc({"doctype": DT, "property": property, "question": question,
		                      "answer": answer or "", "status": "Proposed", "source": "Manual"})
		doc.insert()
	return _out(doc)


def _names(names) -> list[str]:
	if isinstance(names, str):
		try:
			names = json.loads(names)
		except ValueError:
			names = [names]
	if isinstance(names, str):
		names = [names]
	return [str(n) for n in (names or []) if n]


@frappe.whitelist(methods=["POST"])
@require_perm(DT, "write")
def set_status(property: str, names, status: str) -> dict:
	"""Approve, discard or send back to pending one entry or several. All or
	nothing: one refused entry leaves every one as it was."""
	if status not in STATUSES:
		frappe.throw(MESSAGES["bad_status"])
	docs = [_own(property, n) for n in _names(names)]
	sp = "ake_" + frappe.generate_hash(length=8)
	frappe.db.savepoint(sp)
	try:
		for doc in docs:
			if doc.status != status:
				doc.status = status
				doc.save()
	except Exception:
		frappe.db.rollback(save_point=sp)
		raise
	frappe.db.release_savepoint(sp)
	return {"updated": len(docs)}


@frappe.whitelist(methods=["POST"])
@require_perm(DT, "delete")
def remove(property: str, name: str) -> dict:
	"""Delete an entry (an approved one needs approve_knowledge)."""
	doc = _own(property, name)
	doc.delete()
	return {"removed": name}


# ---------------------------------------------------------------------------
# Erasing a guest
# ---------------------------------------------------------------------------


def on_erase_guest(doc, method=None) -> None:
	"""Agent Action Log before_insert: privacy.erase_guest ends with an
	`erase_guest` row. The proposals that came from that guest's
	conversations (by guest or by their reservations) go; approved entries
	keep their text - it was checked free of the guest's data - and lose the
	link. Before insert, because the after_insert clean-up of
	assistant_conversations deletes the WhatsApp conversations. Never raises:
	the log row is written under a savepoint and would be lost with it."""
	if doc.get("action_type") != "erase_guest" or doc.get("reference_doctype") != "Guest":
		return
	guest = doc.get("reference_name")
	if not guest:
		return
	sp = "ake_" + frappe.generate_hash(length=8)
	try:
		frappe.db.savepoint(sp)
		_forget_guest(guest)
		frappe.db.release_savepoint(sp)
	except Exception as exc:
		try:
			frappe.db.rollback(save_point=sp)
		except Exception:
			pass  # the log row's own savepoint decides what survives
		# ids only, no trace: the guest is being erased
		frappe.log_error(title="Assistant Knowledge: erase clean-up failed",
		                 message=f"{type(exc).__name__} for Guest {guest}")


def _forget_guest(guest: str) -> None:
	convs = set(frappe.get_all(CONVERSATION_DT, filters={"guest": guest}, pluck="name"))
	reservations = frappe.get_all("Reservation", filters={"guest": guest}, pluck="name")
	if reservations:
		convs |= set(frappe.get_all(CONVERSATION_DT, filters={"reservation": ("in", reservations)},
		                            pluck="name"))
	if not convs:
		return
	# track_changes keeps the text before each edit (a desk draft greets the guest by name): their
	# versions go too, for the proposals and the approved alike
	names = frappe.get_all(DT, filters={"conversation": ("in", list(convs))}, pluck="name")
	if names:
		frappe.db.delete("Version", {"ref_doctype": DT, "docname": ("in", names)})
	frappe.db.delete(DT, {"conversation": ("in", list(convs)), "status": ("!=", "Approved")})
	for name in frappe.get_all(DT, filters={"conversation": ("in", list(convs))}, pluck="name"):
		frappe.db.set_value(DT, name, "conversation", "", update_modified=False)
