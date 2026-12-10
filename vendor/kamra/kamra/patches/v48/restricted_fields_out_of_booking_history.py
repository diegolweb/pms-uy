"""What only an administrator reads in a booking (its pre-check-in link, the
signature, the key cards, the ID scan) was kept in the history Frappe hands to
anyone who reads the booking. It leaves the rows already written, as the new
ones no longer hold it (authz.restricted_out_of_history). Safe to rerun."""

import frappe

from kamra.authz import restricted_out_of_history


def execute():
	hidden = [df.fieldname for df in frappe.get_meta("Reservation").fields if df.permlevel]
	for name in frappe.get_all("Version", pluck="name", filters={"ref_doctype": "Reservation"},
	                           or_filters=[["data", "like", f'%"{field}"%'] for field in hidden]):
		row = frappe.get_doc("Version", name)
		if restricted_out_of_history(row):
			row.db_set("data", row.data, update_modified=False)
