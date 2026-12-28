"""The longest stay anything here prices, searches or saves.

The work of a quote grows with its nights, and so does the time it holds the
worker: a check-out typed with the wrong year asked for thousands of them and
the server stopped answering everybody (28-12-2026, HR). So the dates asked for
are measured before any night is walked: where a person asks (the desk's and the
web's endpoints, a saved booking or group), never in what they share with the
channels and the scheduled tasks, which look further (500 days)."""

import re

import frappe
from frappe import _
from frappe.utils import date_diff

# Far above any real stay; the public page has the same one.
MOST_NIGHTS = 400
# "122026-12-30", as Chrome's date box can send it: dateutil reads another day in it
_LONG_YEAR = re.compile(r"^\s*[+-]?\d{5,}-")


def assert_stay_length(check_in_date, check_out_date) -> None:
	"""Refuses a stay of more than MOST_NIGHTS, or with a year of more than four digits."""
	if any(_LONG_YEAR.match(str(d or "")) for d in (check_in_date, check_out_date)) \
			or date_diff(check_out_date, check_in_date) > MOST_NIGHTS:
		frappe.throw(_("The stay cannot be longer than {0} nights. Check the dates.").format(MOST_NIGHTS))
