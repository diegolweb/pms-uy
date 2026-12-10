"""Another guest of a stay used to start out "Indian" wherever the hotel was. Where
that is not the country's own start, it is dropped from the rows that hold nothing
but the name written at booking. A row someone went on to fill in stays as it is:
there "Indian" may be what the guest said. Safe to rerun."""

import frappe

from kamra.localization import likely_nationality, pack_for


def execute():
	for prop in frappe.get_all("Property", pluck="name"):
		start = likely_nationality(pack_for(prop))
		if start == "Indian":
			continue
		frappe.db.sql("""
			UPDATE `tabStay Occupant` o
			JOIN `tabReservation` r ON r.name = o.parent AND o.parenttype = 'Reservation'
			   SET o.nationality = %s
			 WHERE r.property = %s AND o.nationality = 'Indian'
			   AND COALESCE(o.age, 0) = 0 AND COALESCE(o.from_precheckin, 0) = 0
			   AND COALESCE(o.gender, '') = '' AND COALESCE(o.id_type, '') = ''
			   AND COALESCE(o.id_number, '') = '' AND COALESCE(o.phone, '') = ''
			   AND COALESCE(o.id_file, '') = '' AND COALESCE(o.photo, '') = ''""", (start, prop))
