"""HR-472: a guest renamed before the name followed (Guest.on_update) left the
old one on their open bookings, bills, itineraries, tickets and laundry. Those
take the guest's current name; closed ones keep theirs. Safe to rerun."""

from kamra.kamra.doctype.guest.guest import align_copied_names


def execute():
	done = align_copied_names()
	print(f"HR-472: {sum(done.values())} copied guest names aligned {done or ''}".rstrip())
