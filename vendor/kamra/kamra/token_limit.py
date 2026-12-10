"""A rate limit per signed link, for public endpoints a page polls.

Many phones leave through one address (a mobile carrier, the hotel's own
wifi), so a tight limit per IP turns paying guests away. The link's token is
the guest: the tight limit goes there and Frappe's `rate_limit` keeps a wide
one per IP, above it, against tokens made up one after another."""

from __future__ import annotations

import hashlib
from functools import wraps

import frappe
from frappe import _

# word for word what Frappe's rate_limit says, so its translations are used
MESSAGE = "You hit the rate limit because of too many requests. Please try after sometime."


def rate_limit_token(limit: int, seconds: int = 3600):
	"""At most `limit` calls per `seconds` with the same `token` (the first
	argument of the endpoint). Like Frappe's, it only counts HTTP requests."""

	def deco(fn):
		@wraps(fn)
		def counted(token, *args, **kwargs):
			if getattr(frappe.local, "request", None):
				# hashed: the token is a credential, and as long as the caller likes
				digest = hashlib.sha256(str(token).encode()).hexdigest()
				key = frappe.cache.make_key(f"rl:{fn.__module__}.{fn.__qualname__}:token:{digest}")
				if not frappe.cache.get(key):
					frappe.cache.setex(key, seconds, 0)
				if frappe.cache.incrby(key, 1) > limit:
					frappe.throw(_(MESSAGE), frappe.RateLimitExceededError)
			return fn(token, *args, **kwargs)
		return counted
	return deco
