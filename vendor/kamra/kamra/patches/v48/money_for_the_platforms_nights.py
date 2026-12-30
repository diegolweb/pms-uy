"""What the hotel has of a guest for the same nights the platform collects is kept on the booking (ota_same_money): what is
over beyond it is the guest's (channel_payments.party_back). Bookings from before say what they said: all the hotel has of
them is that money, when they have any over: what only paid what they owe here (the tax of a document, a person more) is the
guest's again if that is taken off later. Safe to rerun."""

import frappe


def execute():
	from kamra.channel_payments import _TO_COME, PAID_TO_PLATFORM, PLATFORM, SAME_MONEY, _paid_here, _reservation, _taken_over

	names = frappe.get_all("Reservation", filters={
		"ota_collect": ("in", PAID_TO_PLATFORM), "status": ("in", (*_TO_COME, "Checked In")), SAME_MONEY: 0}, pluck="name")
	for name in names:
		res = _reservation(name)
		over = _taken_over(res)
		if over > 0.01 and (same := round(_paid_here(res) if res.ota_collect == PLATFORM else over, 2)) > 0.01:
			frappe.db.set_value("Reservation", name, SAME_MONEY, same, update_modified=False)
