"""The infants of a stay are the ones it was sold with (Reservation.infants): an
age on the register no longer changes its price. The stays already priced without
a child because of an age entered before keep that price: the child is written as
the infant it was sold as, so a later change of a room type's free age leaves them
alone too. Safe to rerun."""

import frappe


def execute():
	frappe.db.sql("""
		UPDATE `tabReservation` r
		JOIN (SELECT o.parent, COUNT(*) AS young
		        FROM `tabStay Occupant` o
		        JOIN `tabReservation` s ON s.name = o.parent
		        JOIN `tabRoom Type` t ON t.name = s.room_type
		       WHERE o.parenttype = 'Reservation' AND o.age > 0
		         AND o.age <= t.free_child_age
		       GROUP BY o.parent) k ON k.parent = r.name
		   SET r.infants = LEAST(r.children, k.young)
		 WHERE r.auto_price = 1 AND COALESCE(r.infants, 0) < LEAST(r.children, k.young)""")
