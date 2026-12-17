"""A request the database dropped because another one was saved at the same moment is made again.

MariaDB drops the whole transaction of one of two requests that meet (1020 "Record has changed since last read",
1213 a deadlock); Frappe raises both as QueryDeadlockError. Nothing of it was written, so it can start over - unless it
already asked something of somebody outside (a gateway, a fiscal service, a lock system), which no rollback undoes.
"""

import random
import time
from functools import wraps

import frappe

ATTEMPTS = 3
NOTHING_BOOKED = "The booking system was busy. Nothing was booked; please try again."


def no_way_back() -> None:
	"""Call it right before asking anything of somebody outside, or before a commit that must not be repeated: from here
	on a lost transaction is an error, never a second go."""
	frappe.flags.kamra_no_way_back = True


def wait_turn(property: str | None) -> None:
	"""The first thing a request does that goes on to write over a stay and its bills: wait for the property's row, as a
	booking does, and only then read. The order is the property, the stay, its bills: a check-out that held a stay and then
	asked for the property met the booking that held the property and was reading the stays (1213). And what it reads is of
	after the wait, so the counters that the one before moved are not news to it (1020), however many are in line.

	Nothing for a request that has written something: that cannot start over."""
	if not property or frappe.db.transaction_writes:
		return
	from kamra.kamra.doctype.reservation.reservation import lock_property_for_inventory
	frappe.db.rollback()  # what was read so far, to know who asks and for which property
	lock_property_for_inventory(property)


def stay_property(reservation: str, *args, **kwargs) -> str | None:
	return frappe.db.get_value("Reservation", reservation, "property")


def folio_property(folio: str, *args, **kwargs) -> str | None:
	return frappe.db.get_value("Folio", folio, "property")


def asked_property(property: str, *args, **kwargs) -> str:
	return property


def retry_lost_race(fn=None, *, entry_only: bool = True, refusal: str | None = None, turn=None):
	"""Run `fn` again, twice at most and after a short wait, when the database dropped its transaction. Only that error,
	and never past no_way_back() or a commit.

	entry_only: only when `fn` is what the request asked for. Called from inside another operation it runs as it is: the
	rollback would take what that one had written or locked. False is for an endpoint that commits part of its work and
	says itself when there is no way back (public_api.book).

	refusal: what whoever asked reads when every go was lost and nothing of it was kept.

	turn: from what `fn` was asked, the property each go waits for first (wait_turn)."""
	if fn is None:
		return lambda f: retry_lost_race(f, entry_only=entry_only, refusal=refusal, turn=turn)

	@wraps(fn)
	def wrapper(*args, **kwargs):
		if frappe.flags.kamra_retrying or (entry_only and not _is_the_request(fn)):
			return fn(*args, **kwargs)
		messages = len(frappe.local.message_log or [])
		frappe.flags.kamra_retrying = True
		try:
			for attempt in range(1, ATTEMPTS + 1):
				frappe.flags.kamra_no_way_back = False
				try:
					if turn:
						wait_turn(turn(*args, **kwargs))
					if entry_only:
						frappe.db.after_commit.add(no_way_back)
					return fn(*args, **kwargs)
				except frappe.QueryDeadlockError:
					if frappe.flags.kamra_no_way_back or (attempt == ATTEMPTS and not refusal):
						raise
					frappe.db.rollback()
					del frappe.local.message_log[messages:]  # what the lost attempt had to say
					if attempt == ATTEMPTS:
						frappe.throw(frappe._(refusal), title=frappe._("Try again"))
					time.sleep(random.uniform(0.02, 0.08) * attempt)
		finally:
			frappe.flags.kamra_retrying = False
	return wrapper


def _is_the_request(fn) -> bool:
	"""Whether the request called `fn` by name, or an app's own version of it (override_whitelisted_methods)."""
	cmd = (frappe.local.form_dict or {}).get("cmd") if getattr(frappe.local, "request", None) else None
	return bool(cmd) and str(cmd).rsplit(".", 1)[-1] == fn.__name__
