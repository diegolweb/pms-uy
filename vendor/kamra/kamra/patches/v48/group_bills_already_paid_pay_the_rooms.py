"""A group that paid on its bill, with no main room nor a company that pays its
rooms: that bill pays them (kamra.group_deposit), and the money goes where it
belongs. Those that paid before this was so, with a room still to come or in
house. Every other group is left alone. Safe to rerun."""

import frappe


def execute():
	frappe.reload_doc("kamra", "doctype", "group_booking")
	from kamra.group_deposit import WAITING, take_rooms
	from kamra.group_money import settle

	for (group,) in frappe.db.sql(
			"""SELECT DISTINCT g.name FROM `tabGroup Booking` g
			   JOIN `tabFolio` f ON f.group_booking = g.name AND f.folio_type = 'Group'
			     AND f.status = 'Open' AND f.payments_total > 0
			   JOIN `tabReservation` r ON r.group_booking = g.name AND r.status IN %s
			   WHERE IFNULL(g.master_reservation, '') = ''
			     AND g.bill_pays_rooms = 0""", ((*WAITING, "Confirmed", "Checked In"),)):
		take_rooms(group)
		settle(group)
