"""Days sent to the channel manager beyond the 500 it keeps were recorded as
accepted, so when one of them enters the window nothing is sent for it and the
platforms sell it at the rate plan's default. Forget what is recorded from a
year ahead on and queue those dates: whatever the platforms have wrong goes out
in the next pass, and the rest as each day enters the window."""

import json

import frappe
from frappe.utils import add_days, nowdate


def execute():
	from kamra.channel_ari import ARI_HORIZON_DAYS, _queue, outbox_connections
	start = str(add_days(nowdate(), 365))
	for row in frappe.get_all("Channel ARI State", fields=["name", "sent_values"]):
		try:
			days = json.loads(row.sent_values or "{}")
		except ValueError:
			continue
		kept = {d: v for d, v in days.items() if d < start}
		if len(kept) != len(days):
			frappe.db.set_value("Channel ARI State", row.name, "sent_values", json.dumps(kept, sort_keys=True),
			                    update_modified=False)
	for c in outbox_connections():
		_queue(c.name, c.property, start, add_days(nowdate(), ARI_HORIZON_DAYS - 1), "both",
		       "Days beyond the provider's window", False)
