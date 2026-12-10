# Copyright (c) 2026, HeyKoala and contributors
# For license information, please see license.txt

from frappe.model.document import Document

from kamra.localization import pack_for, services_tax_rate


class Experience(Document):
	def insert(self, *args, **kwargs):
		# a tax left empty is the country's rate on guest services. Here and not in
		# before_insert: by then an empty number is already 0, which is a rate too
		if self.get("gst_rate") is None and self.property:
			self.gst_rate = services_tax_rate(pack_for(self.property), self.property)
		return super().insert(*args, **kwargs)
