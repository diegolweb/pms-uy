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


def no_way_back() -> None:
	"""Call it right before asking anything of somebody outside, or before a commit that must not be repeated: from here
	on a lost transaction is an error, never a second go."""
	frappe.flags.kamra_no_way_back = True


def retry_lost_race(fn=None, *, entry_only: bool = True):
	"""Run `fn` again, twice at most and after a short wait, when the database dropped its transaction. Only that error,
	and never past no_way_back() or a commit.

	entry_only: only when `fn` is what the request asked for. Called from inside another operation it runs as it is: the
	rollback would take what that one had written or locked. False is for an endpoint that commits part of its work and
	says itself when there is no way back (public_api.book)."""
	if fn is None:
		return lambda f: retry_lost_race(f, entry_only=entry_only)

	@wraps(fn)
	def wrapper(*args, **kwargs):
		if frappe.flags.kamra_retrying or (entry_only and not _is_the_request(fn)):
			return fn(*args, **kwargs)
		messages = len(frappe.local.message_log or [])
		frappe.flags.kamra_retrying = True
		try:
			for attempt in range(1, ATTEMPTS + 1):
				frappe.flags.kamra_no_way_back = False
				if entry_only:
					frappe.db.after_commit.add(no_way_back)
				try:
					return fn(*args, **kwargs)
				except frappe.QueryDeadlockError:
					if attempt == ATTEMPTS or frappe.flags.kamra_no_way_back:
						raise
					frappe.db.rollback()
					del frappe.local.message_log[messages:]  # what the lost attempt had to say
					time.sleep(random.uniform(0.02, 0.08) * attempt)
		finally:
			frappe.flags.kamra_retrying = False
	return wrapper


def _is_the_request(fn) -> bool:
	"""Whether the request called `fn` by name, or an app's own version of it (override_whitelisted_methods)."""
	cmd = (frappe.local.form_dict or {}).get("cmd") if getattr(frappe.local, "request", None) else None
	return bool(cmd) and str(cmd).rsplit(".", 1)[-1] == fn.__name__
