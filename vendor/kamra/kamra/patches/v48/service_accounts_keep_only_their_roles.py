"""Booking options and quotes now take the service account role, so a key that
only answers guests no longer needs Front Desk. Safe to rerun."""

from kamra.service_accounts import keep_only_scope_roles


def execute():
	keep_only_scope_roles()
