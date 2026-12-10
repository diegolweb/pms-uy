"""Requests that only read (the Today board and its cards): what they work out
by posting and rolling back (api._checkout_projection) is rolled back with the
whole transaction, so the rows it locked are let go at once and a deadlock
only costs the figure, never the request."""

from __future__ import annotations

import functools
from contextlib import contextmanager

import frappe

FLAG = "kamra_reading"


def reading_now() -> bool:
	return bool(frappe.flags.get(FLAG))


@contextmanager
def reading():
	was = frappe.flags.get(FLAG)
	frappe.flags[FLAG] = True
	try:
		yield
	finally:
		frappe.flags[FLAG] = was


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
