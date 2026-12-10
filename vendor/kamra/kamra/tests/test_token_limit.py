"""A signed link has its own rate limit, apart from the address it comes from."""

from types import SimpleNamespace
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from kamra import public_api
from kamra.token_limit import rate_limit_token


class Counters:
	"""The three redis calls a counter needs, in memory."""

	def __init__(self):
		self.rows = {}

	def make_key(self, key):
		return key.encode()

	def get(self, key):
		return self.rows.get(key)

	def setex(self, key, seconds, value):
		self.rows[key] = value

	def incrby(self, key, by):
		self.rows[key] = self.rows.get(key, 0) + by
		return self.rows[key]


class TokenLimitTestCase(IntegrationTestCase):
	def setUp(self):
		self.counters = Counters()
		for target, name, value in (
			(frappe, "cache", self.counters),
			(frappe.local, "request", SimpleNamespace(method="POST")),
			(frappe.local, "request_ip", "203.0.113.7"),
		):
			p = patch.object(target, name, value, create=True)
			p.start()
			self.addCleanup(p.stop)

	def test_each_token_has_its_own_count(self):
		seen = []
		endpoint = rate_limit_token(3)(lambda token: seen.append(token))
		for _ in range(3):
			endpoint("one")
		with self.assertRaises(frappe.RateLimitExceededError):
			endpoint("one")
		endpoint(token="two")
		self.assertEqual(seen, ["one"] * 3 + ["two"])
		self.assertNotIn("one", str(self.counters.rows), "the token is a credential: only its hash is kept")

	def test_without_a_request_nothing_is_counted(self):
		frappe.local.request = None
		endpoint = rate_limit_token(1)(lambda token: token)
		self.assertEqual([endpoint("one"), endpoint("one")], ["one", "one"])

	def test_the_limits_of_the_public_pages(self):
		"""Guests behind one address (a carrier, the hotel's wifi) keep booking and paying."""
		def allowed(fn, per_ip):
			"""What the counters let through with one token, and with a new one each time."""
			out = []
			for tokens in (lambda i: "same", lambda i: f"t{i}"):
				self.counters.rows.clear()
				for i in range(per_ip + 1):
					frappe.local.form_dict = frappe._dict(token=tokens(i))
					try:
						fn(tokens(i))
					except frappe.RateLimitExceededError:
						out.append(i)
						break
					except Exception:
						pass  # not a real token: the count is what matters
			return out

		form = frappe.local.form_dict
		try:
			with patch.object(public_api, "_res_by_status_token", side_effect=frappe.PermissionError), \
			     patch.object(public_api, "_res_by_token", side_effect=frappe.PermissionError):
				self.assertEqual(allowed(public_api.booking_status, 1200), [240, 1200])
				self.assertEqual(allowed(lambda t: public_api.precheckin_upload_id(t, data="x"), 60), [10, 60])
				self.assertEqual(allowed(public_api.precheckin_submit, 60), [60, 60])
				self.assertEqual(allowed(public_api.booking_payment_link, 20), [20, 20])
		finally:
			frappe.local.form_dict = form
