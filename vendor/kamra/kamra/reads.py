"""Requests that only read (the Today board and its cards): what they work out
by posting and rolling back (api._checkout_projection) is rolled back with the
whole transaction, so the rows it locked are let go at once, and a deadlock
is worked out again (may_repeat): if it keeps losing, it costs the figure,
never the request. Nothing of this reaches a request that has written
something (undo_everything): its transaction is its own.

`trial`: what is posted only to be rolled back takes no number."""

from __future__ import annotations

import functools
import random
import time
from contextlib import contextmanager

import frappe

from kamra.lost_race import ATTEMPTS

FLAG = "kamra_reading"
TRIAL = "kamra_trial"
# how long a request that only reads may take in all to work its lost figures out again, in seconds
PATIENCE = 3


def reading_now() -> bool:
	return bool(frappe.flags.get(FLAG))


@contextmanager
def reading(on: bool = True):
	"""What runs inside writes nothing. `on` False: a part of it that does."""
	was = frappe.flags.get(FLAG)
	frappe.flags[FLAG] = (was or time.monotonic() + PATIENCE) if on else None
	try:
		yield
	finally:
		frappe.flags[FLAG] = was


def undo_everything() -> bool:
	"""Whether the whole transaction may be rolled back: the request only reads,
	and nothing has been written in it since it began. Frappe counts the writes,
	and forgets them all when it rolls back to a savepoint: what a read undoes
	that way goes through `undo_to`, which keeps the count."""
	db = frappe.db
	return reading_now() and not db.transaction_writes and not getattr(db, "_disable_transaction_control", 0)


def undo_to(save_point: str, writes: int) -> None:
	"""Roll back to a savepoint, where `writes` (db.transaction_writes as it was
	taken) had been written: they are still there, and count."""
	frappe.db.rollback(save_point=save_point)
	frappe.db.transaction_writes = writes


def may_repeat(attempt: int) -> bool:
	"""After a short wait, whether a figure lost to another request is worked out
	again: ATTEMPTS at most, within the PATIENCE of the request."""
	if attempt >= ATTEMPTS or time.monotonic() >= (frappe.flags.get(FLAG) or 0):
		return False
	short_wait(attempt)
	return True


def short_wait(attempt: int) -> None:
	time.sleep(random.uniform(0.02, 0.08) * attempt)


@contextmanager
def trial():
	"""What is posted inside is rolled back. The bills it opens take a name of
	their own, not the next number: the counter is one row that every request
	saving something holds, so a read that asked it for one lost the race to
	them (1020) and spent nobody's number but their time."""
	was = frappe.flags.get(TRIAL)
	frappe.flags[TRIAL] = was or {"id": frappe.generate_hash(length=10), "bills": 0}
	try:
		yield
	finally:
		frappe.flags[TRIAL] = was


def trial_name(prefix: str) -> str | None:
	"""The name of a bill opened in a trial, in the order they are opened and
	after the real ones; None outside one."""
	now = frappe.flags.get(TRIAL)
	if not now:
		return None
	now["bills"] += 1
	return f"{prefix}-T{now['id']}-{now['bills']:03d}"


def _called_over_the_web(fn) -> bool:
	"""The request is this endpoint itself (/api/method/<it>): no other code of
	the request ran before it and wrote something the rollback would take."""
	if not getattr(frappe.local, "request", None):
		return False
	return (frappe.form_dict.get("cmd") or "") == f"{fn.__module__}.{fn.__name__}"


def reads_only(fn):
	"""For an endpoint that writes nothing: see the module. Only when it is the
	request (a call from other code, or a test, keeps its transaction)."""
	@functools.wraps(fn)
	def wrapper(*args, **kwargs):
		if not _called_over_the_web(fn):
			return fn(*args, **kwargs)
		with reading():
			return fn(*args, **kwargs)
	return wrapper
