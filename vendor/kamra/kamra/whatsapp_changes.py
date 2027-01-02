"""What is said of a WhatsApp message already in the conversation: a reaction to
it, its new text, or that it was deleted.

Each one is a row more of WhatsApp Message (a type of its own, EVENTS) with the
Meta id of the message it is about (`refers_to`) and Meta's time as its own.
Nothing is overwritten: whoever reads a conversation puts them together (`fold`),
so a notice that comes twice is dropped like any message and one that comes late
never beats a newer one."""

from __future__ import annotations

import unicodedata

import frappe

DT = "WhatsApp Message"
# Meta's type -> WhatsApp Message.message_type
TYPES = {"reaction": "Reaction", "edit": "Edit", "revoke": "Deleted"}
EVENTS = tuple(TYPES.values())
REACTION_DAYS = 30  # Meta takes no reaction to an older message
# what fold() reads of a row
FIELDS = ["name", "direction", "message_type", "content", "status", "error", "creation",
          "meta_message_id", "refers_to"]
SIDES = {"Inbound": "guest", "Outbound": "property"}


def words_of(msg: dict) -> str:
	"""What a person wrote in a message: its text, or the caption of a photo, video or document."""
	for kind, field in (("text", "body"), ("image", "caption"), ("video", "caption"), ("document", "caption")):
		part = msg.get(kind)
		if isinstance(part, dict) and part.get(field):
			return str(part[field])
	return ""


def read(msg: dict) -> frappe._dict | None:
	"""A reaction, an edit or a deletion as Meta tells it, or None for any other
	message: `type`, `refers_to`, `content` (the emoji, "" when it is taken away;
	the new text), `kind` (what the edited message is) and `missing`, the keys it
	came with when it does not say what it should: those, and never a text or a
	number. Without the message it is about it stays as Meta's word, type Other."""
	kind = str(msg.get("type") or "").lower()
	if kind not in TYPES:
		return None
	said = msg.get(kind) if isinstance(msg.get(kind), dict) else {}
	refers_to = said.get("message_id" if kind == "reaction" else "original_message_id")
	out = frappe._dict(meta=kind, type=TYPES[kind], refers_to=str(refers_to or "") or None, content="",
	                   kind=kind, missing=None)
	inner = {}
	if kind == "reaction":
		out.content = str(said.get("emoji") or "")
	elif kind == "edit":
		inner = said.get("message") if isinstance(said.get("message"), dict) else {}
		of = str(inner.get("type") or "").lower()
		# a photo whose caption was taken away keeps Meta's word, as a photo without one
		out.content = words_of(inner) or (of if of in ("image", "video", "document") else "")
		if out.content:
			out.kind = of or "text"
	if not out.refers_to or (kind == "edit" and not out.content):
		out.missing = "; ".join(f"{name}: {', '.join(sorted(map(str, part)))}"[:400] for name, part in (
			("message", msg), (kind, said), *([(f"{kind}.message", inner)] if kind == "edit" else [])))
	if not out.refers_to and not (kind == "edit" and out.content):
		out.update(type="Other", content=kind)
	return out


def fold(rows: list) -> list:
	"""A conversation's messages, oldest first, each with what was said of it:
	`reactions` ([{"by": "guest" | "property", "emoji"}], one per side), `reaction_error`
	(the hotel's last one did not reach), `edited_at`, `before` (the texts it had),
	`edit_lost` (edited, and the new text is not known) and `deleted`: then, no text at
	all. Its `content` is the current one. What refers to a message that is not in
	`rows`, or edits or deletes the other side's, touches none: it stays as a row."""
	def when(r):
		return r.creation, str(r.name)

	messages = [r for r in rows if r.message_type not in EVENTS]
	known = {r.meta_message_id: r for r in messages if r.meta_message_id}
	reacted: dict = {}
	alone: dict = {}
	for m in messages:
		m.update(reactions=[], reaction_error=None, edited_at=None, before=[], edit_lost=False, deleted=False)
	for e in sorted((r for r in rows if r.message_type in EVENTS), key=when):
		target = known.get(e.refers_to)
		if e.message_type == "Reaction":
			if e.status == "Failed":
				if target:
					target.reaction_error = e.error
				continue
			if target:
				target.reaction_error = None
			reacted[(e.refers_to, e.direction)] = e
		elif not target or target.direction != e.direction:
			alone[(e.refers_to or e.name, e.direction)] = e  # the latest: a deletion comes after every edit
		elif e.message_type == "Deleted":
			target.deleted = True
		else:
			target.edited_at = e.creation
			target.edit_lost = bool(target.content) and not e.content
			if e.content and e.content != target.content:
				if target.content:
					target.before.append(target.content)
				target.content = e.content
	for side in ("Inbound", "Outbound"):
		for (ref, direction), e in reacted.items():
			if direction != side or not e.content:
				continue
			if ref in known:
				known[ref].reactions.append({"by": SIDES[side], "emoji": e.content})
			else:
				alone[(ref, side, "reaction")] = e
	for m in messages:
		if m.deleted:
			m.update(content="", before=[], reactions=[], reaction_error=None, edited_at=None, edit_lost=False)
			if "transcript" in m:
				m.transcript = None
	for e in alone.values():
		e.update(reactions=[], reaction_error=None, before=[], deleted=e.message_type == "Deleted",
		         edited_at=e.creation if e.message_type == "Edit" else None,
		         edit_lost=e.message_type == "Edit" and not e.content)
	return sorted([*messages, *alone.values()], key=when)


def _ends(number: str, direction: str) -> dict:
	"""The filter of one side's messages in the conversation with `number`."""
	from kamra.assistant_conversations import _forms
	return {"direction": direction, "from_number" if direction == "Inbound" else "to_number":
	        ("in", _forms(number) or [number])}


def is_deleted(property: str, number: str, direction: str, meta_message_id: str | None) -> bool:
	"""Who sent this message of the conversation deleted it."""
	return bool(meta_message_id and frappe.db.exists(DT, {
		"property": property, "message_type": "Deleted", "refers_to": meta_message_id, **_ends(number, direction)}))


def says_something_new(property: str, number: str, event, at) -> bool:
	"""The guest's edit changes what the hotel reads: not the same text, nor one older than the one it has, nor one of
	a message deleted since. One whose text or message Kamra does not know does: somebody has to look."""
	if not (event.refers_to and event.content):
		return True
	rows = [r for field in ("meta_message_id", "refers_to") for r in frappe.get_all(DT, fields=FIELDS, filters={
		"property": property, field: event.refers_to, **_ends(number, "Inbound")})]
	if any(r.message_type == "Edit" and r.creation > at for r in rows):
		return False
	now = next((m for m in fold(rows) if m.meta_message_id == event.refers_to or m.refers_to == event.refers_to), None)
	return not now or not (now.deleted or now.content == event.content)


def settle_deleted(property: str, number: str, meta_message_id: str) -> None:
	"""A message the guest deleted waits for no answer, nor do its edits."""
	from kamra.realtime import messages_changed
	rows = [name for field in ("meta_message_id", "refers_to") for name in frappe.get_all(DT, pluck="name", filters={
		"property": property, field: meta_message_id, "answered": 0, **_ends(number, "Inbound")})]
	if rows:
		frappe.db.set_value(DT, {"name": ("in", rows)}, "answered", 1, update_modified=False)
		messages_changed(property)


def attend(property: str, number: str, meta_message_id: str) -> None:
	"""The hotel reacted to this message: if it is the guest's last one, the guest is answered."""
	from kamra.whatsapp import settle
	ours = {"property": property, **_ends(number, "Inbound")}
	last = frappe.get_all(DT, fields=["meta_message_id", "creation"], order_by="creation desc, name desc", limit=1,
	                      filters={**ours, "message_type": ("not in", EVENTS)})
	if not last or last[0].meta_message_id != meta_message_id:
		return
	edits = frappe.get_all(DT, pluck="creation", filters={**ours, "refers_to": meta_message_id, "message_type": "Edit"})
	settle(property, number, max([last[0].creation, *edits]))


def takes_reaction(row) -> bool:
	"""Meta takes a reaction to this message: it has its id, went out, is there and has under 30 days."""
	from frappe.utils import add_days, get_datetime, now_datetime
	return bool(row.meta_message_id and row.message_type not in EVENTS and row.status != "Failed"
	            and not row.get("deleted") and get_datetime(row.creation) > add_days(now_datetime(), -REACTION_DAYS))


def is_emoji(text: str) -> bool:
	"""One emoji, with its skin tone, joiners and variation marks: no letters, no spaces."""
	return 0 < len(text) <= 32 and not text.isascii() and all(
		unicodedata.category(ch)[0] in "SM" or unicodedata.category(ch) == "Cf" or ch in "0123456789#*‼⁉"
		for ch in text)
