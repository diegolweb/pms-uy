"""Housekeeping's photos were stored public (hk_upload_media), where anyone
with the address opens them. The ones already there move to private, as the
new ones are. Safe to rerun; one whose file is gone is left as it is."""

import frappe


def execute():
	for name in frappe.get_all("File", pluck="name", filters={
			"attached_to_doctype": "Housekeeping Task", "is_private": 0, "is_folder": 0}):
		frappe.db.savepoint("hk_photo")
		try:
			doc = frappe.get_doc("File", name)
			doc.is_private = 1
			doc.save(ignore_permissions=True)
		except Exception:
			frappe.db.rollback(save_point="hk_photo")
			frappe.log_error(title="housekeeping photo not moved to private", message=name)
