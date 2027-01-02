"""The booking and the guest of a service ticket moved to permlevel 1: whoever
works tickets without seeing bookings (housekeeping) no longer reads them, not
even through Frappe's general API. Two things the DocType JSON cannot do:

- A site that edited Service Ticket in Role Permission Manager has Custom
  DocPerms, which replace the JSON rows: with no row at level 1 nobody would
  read those fields there, and a new ticket would lose its booking. Each role
  gets the level its own rows call for, once.
- The change history already written named them (authz.restricted_out_of_history).

Safe to rerun."""

import frappe
from frappe.utils import cint

from kamra.authz import perm_roles, restricted_out_of_history

DT = "Service Ticket"


def execute():
	rows = frappe.get_all("Custom DocPerm", filters={"parent": DT},
	                      fields=["role", "permlevel", "if_owner", "read", "write", "create"])
	have = {r.role for r in rows if cint(r.permlevel) == 1}
	sees_bookings = perm_roles("Reservation", "view_stays")
	for r in rows:
		sees = r.role in sees_bookings and cint(r.read)
		if cint(r.permlevel) or cint(r.if_owner) or r.role in have or not (sees or cint(r.create)):
			continue
		frappe.get_doc({
			"doctype": "Custom DocPerm", "parent": DT, "parenttype": "DocType", "parentfield": "permissions",
			"role": r.role, "permlevel": 1, "read": cint(bool(sees)),
			# whoever opens tickets still saves the booking they are about
			"write": cint(bool(cint(r.create) or (sees and cint(r.write)))),
		}).insert(ignore_permissions=True)
		have.add(r.role)
	frappe.clear_cache(doctype=DT)

	hidden = [df.fieldname for df in frappe.get_meta(DT).fields if df.permlevel]
	for name in frappe.get_all("Version", pluck="name", filters={"ref_doctype": DT},
	                           or_filters=[["data", "like", f'%"{field}"%'] for field in hidden]):
		row = frappe.get_doc("Version", name)
		if restricted_out_of_history(row):
			row.db_set("data", row.data, update_modified=False)
