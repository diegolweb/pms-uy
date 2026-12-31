"""The Message Center's number: how many conversations wait for the hotel's
answer, for the menu of every screen (frontend/src/lib/unansweredMessages.ts).
Each channel keeps its own rule, the one its list goes by."""

from __future__ import annotations

import frappe
from frappe import _

from kamra import channel_messages, whatsapp
from kamra.authz import assert_property_access, perm_roles, role_names

CHANNELS = ((channel_messages.DT, channel_messages.count_unanswered),
            ("WhatsApp Message", whatsapp.count_unanswered))


@frappe.whitelist()
def unanswered(property: str) -> dict:
	"""{"count"}: the conversations that wait, of the channels this user may
	answer. From Kamra's own tables: it never asks a platform."""
	counts = [count for doctype, count in CHANNELS
	          if frappe.has_permission(doctype, "reply_messages", ignore_share_permissions=True)]
	if not counts:
		roles = set().union(*(perm_roles(doctype, "reply_messages") for doctype, _count in CHANNELS))
		frappe.throw(_("Not permitted - needs one of: {0}.").format(role_names(roles)), frappe.PermissionError)
	assert_property_access(property)
	return {"count": sum(count(property) for count in counts)}
