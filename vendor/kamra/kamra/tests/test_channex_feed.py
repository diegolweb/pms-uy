"""Channex inbound: booking revisions feed, ack after commit, idempotency.

Channex's booking webhook is a signal (ids only); the booking itself is read
from the booking_revisions feed, applied, committed and only then acked -
Channex wipes the guest's contact data from an acked revision. No HTTP here:
FakeChannex stands in for channex._request."""

import copy
import hashlib
import hmac
import json
import time
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase, UnitTestCase
from frappe.utils import add_days, nowdate

from kamra import channel_manager as cm
from kamra.channels import channex


def doc_revision(**kw) -> dict:
	"""The booking revision of Channex's public documentation: one room on
	Booking.com, in GBP, with breakfast and a card guarantee."""
	rev = {
		"id": "6f3f2b9c-rev-doc", "property_id": "prop-doc", "booking_id": "b-doc",
		"unique_id": "BDC-9996013801", "ota_reservation_code": "9996013801",
		"ota_name": "Booking.com", "status": "new",
		"arrival_date": "2019-04-26", "departure_date": "2019-04-27", "arrival_hour": "10:00",
		"amount": "220.00", "currency": "GBP", "ota_commission": "10.00",
		"notes": "Non-smoking room", "inserted_at": "2019-04-23T12:22:21.000000",
		"customer": {"name": "John", "surname": "Smith", "phone": "+44 7700 900123",
		             "mail": "john.smith@example.test", "address": "1 Test Street", "country": "GB"},
		"services": [{"name": "Breakfast", "type": "Breakfast", "persons": 2, "nights": 1,
		              "total_price": "20.00"}],
		"guarantee": {"card_number": "4111111111111111", "card_type": "visa",
		              "cardholder_name": "John Smith", "cvv": "123", "expiration_date": "10/2030"},
		"rooms": [{"checkin_date": "2019-04-26", "checkout_date": "2019-04-27",
		           "room_type_id": "rt-doc", "rate_plan_id": "rp-doc", "amount": "200.00",
		           "days": {"2019-04-26": "200.00"},
		           "occupancy": {"adults": 2, "children": 0, "infants": 0}}],
	}
	rev.update(kw)
	return rev


class ChannexRevisionParsingTestCase(UnitTestCase):
	def test_documented_revision_is_one_book_event(self):
		events = channex.revision_events(doc_revision())
		self.assertEqual(len(events), 1)
		e = events[0]
		self.assertEqual(e["event"], "book")
		self.assertEqual(e["ota_ref"], "9996013801")
		self.assertEqual(e["booking_id"], "9996013801")
		self.assertEqual(e["revision_id"], "6f3f2b9c-rev-doc")
		self.assertEqual(e["channel"], "Booking.com")
		self.assertEqual(e["room_type_external_id"], "rt-doc")
		self.assertEqual(e["external_rate_id"], "rp-doc")
		self.assertEqual((e["check_in"], e["check_out"]), ("2019-04-26", "2019-04-27"))
		self.assertEqual(e["total"], 220.0)
		self.assertEqual(e["nightly"], [{"date": "2019-04-26", "amount": 200.0}])
		self.assertEqual(e["commission"], 10.0)
		self.assertEqual(e["adults"], 2)
		self.assertEqual(e["currency"], "GBP")
		self.assertEqual(e["guest_name"], "John Smith")
		self.assertEqual(e["email"], "john.smith@example.test")
		self.assertIn("Non-smoking room", e["notes"])
		self.assertIn("Breakfast", e["notes"])
		self.assertIn("10:00", e["notes"])

	def test_occupancy_option_books_under_its_parent_rate_plan(self):
		# Booking OBP: the room comes with the option's id and the real plan in meta.
		room = dict(doc_revision()["rooms"][0], rate_plan_id="opt-2-adults",
		            meta={"parent_rate_plan_id": "rp-doc"})
		events = channex.revision_events(doc_revision(rooms=[room]))
		self.assertEqual(events[0]["external_rate_id"], "rp-doc")
		# Without meta, or with an empty parent, it is the rate plan id as before.
		for meta in (None, {}, {"parent_rate_plan_id": ""}):
			room = dict(doc_revision()["rooms"][0], meta=meta)
			events = channex.revision_events(doc_revision(rooms=[room]))
			self.assertEqual(events[0]["external_rate_id"], "rp-doc")

	def test_two_rooms_split_ref_total_and_commission(self):
		rooms = [dict(doc_revision()["rooms"][0], room_type_id="rt-a", amount="200.00",
		              days={"2019-04-26": "200.00"}),
		         dict(doc_revision()["rooms"][0], room_type_id="rt-b", amount="100.00",
		              days={"2019-04-26": "100.00"})]
		events = channex.revision_events(doc_revision(
			ota_reservation_code="X", amount="300.00", ota_commission="30.00", rooms=rooms))
		self.assertEqual([e["ota_ref"] for e in events], ["X-0", "X-1"])
		self.assertEqual([e["booking_id"] for e in events], ["X", "X"])
		self.assertEqual([e["total"] for e in events], [200.0, 100.0])
		self.assertEqual([e["commission"] for e in events], [20.0, 10.0])
		self.assertEqual([e["room_type_external_id"] for e in events], ["rt-a", "rt-b"])

	def test_modified_and_cancelled_statuses(self):
		self.assertEqual({e["event"] for e in channex.revision_events(doc_revision(status="modified"))},
		                 {"modify"})
		events = channex.revision_events(doc_revision(status="cancelled"))
		self.assertEqual(len(events), 1)
		self.assertEqual(events[0]["event"], "cancel")
		self.assertEqual(events[0]["booking_id"], "9996013801")
		self.assertEqual(events[0]["ota_ref"], "9996013801")
		self.assertEqual(events[0]["channel"], "Booking.com")

	def test_card_guarantee_never_reaches_the_events(self):
		for status in ("new", "modified", "cancelled"):
			dumped = json.dumps(channex.revision_events(doc_revision(status=status)))
			self.assertNotIn("411111", dumped)
			self.assertNotIn("guarantee", dumped)
			self.assertNotIn("cvv", dumped)

	def test_signal_webhook_parses_to_nothing(self):
		conn = frappe._dict(name="CMC-X", provider="Channex", external_property_id="prop-doc")
		self.assertEqual(channex.parse_webhook(
			conn, {"event": "booking", "payload": {"booking_id": "b", "revision_id": "r"}}), [])

	def test_full_payload_webhook_still_parses_as_a_revision(self):
		conn = frappe._dict(name="CMC-X", provider="Channex", external_property_id="prop-doc")
		events = channex.parse_webhook(conn, {"event": "booking", "payload": doc_revision()})
		self.assertEqual([e["ota_ref"] for e in events], ["9996013801"])

	def test_verify_signature(self):
		secret, body, ts = "s3cret", b'{"event":"booking"}', "1763251200"
		good = hmac.new(secret.encode(), f"{ts}.".encode() + body, hashlib.sha256).hexdigest()
		now = float(ts) + 10
		self.assertTrue(channex.verify_signature(secret, ts, good, body, now=now))
		self.assertFalse(channex.verify_signature(secret, ts, "0" * 64, body, now=now))
		self.assertFalse(channex.verify_signature(secret, ts, good, body + b" ", now=now))
		self.assertFalse(channex.verify_signature(secret, ts, good, body, now=float(ts) + 301))
		self.assertTrue(channex.verify_signature(secret, ts, f"{'0' * 64},{good}", body, now=now))
		self.assertFalse(channex.verify_signature(secret, None, good, body, now=now))
		self.assertFalse(channex.verify_signature(secret, ts, None, body, now=now))
		self.assertFalse(channex.verify_signature(secret, "not-a-number", good, body, now=now))


class _Response:
	def __init__(self, status_code, body=None, headers=None):
		self.status_code, self._body, self.headers = status_code, body, headers or {}
		self.text = json.dumps(body) if body is not None else ""

	def json(self):
		if self._body is None:
			raise ValueError("no json")
		return self._body


class ChannexRequestTestCase(UnitTestCase):
	def conn(self):
		c = frappe._dict(name="CMC-X", provider="Channex", endpoint="http://channex.test/api/v1",
		                 external_property_id="prop-1")
		c.get_password = lambda *a, **k: "key-1"
		return c

	def test_fetch_feed_asks_for_the_oldest_unacked_first(self):
		body = {"meta": {"page": 1}, "data": [
			{"type": "booking_revision", "id": "r1", "attributes": {"id": "r1", "status": "new"}},
			{"type": "booking_revision", "id": "r2", "attributes": {"status": "new"}}]}
		with patch("requests.request", return_value=_Response(200, body)) as req:
			revs = channex.fetch_feed(self.conn())
		self.assertEqual([r["id"] for r in revs], ["r1", "r2"])
		args, kwargs = req.call_args
		self.assertEqual(args[0], "GET")
		self.assertEqual(args[1], "http://channex.test/api/v1/booking_revisions/feed")
		self.assertEqual(kwargs["params"], {"filter[property_id]": "prop-1",
			"order[inserted_at]": "asc", "pagination[page]": 1, "pagination[limit]": 100})
		self.assertEqual(kwargs["headers"]["user-api-key"], "key-1")
		self.assertEqual(kwargs["timeout"], 20)

	def test_429_raises_rate_limited_with_retry_after(self):
		with patch("requests.request", return_value=_Response(429, {"errors": {"code": "too_many"}},
		                                                     {"Retry-After": "30"})):
			with self.assertRaises(channex.ChannexRateLimited) as ctx:
				channex.fetch_feed(self.conn())
		self.assertEqual(ctx.exception.retry_after, 30)
		self.assertEqual(ctx.exception.status, 429)

	def test_429_without_a_usable_retry_after_waits_60(self):
		with patch("requests.request", return_value=_Response(429, None, {"Retry-After": "soon"})):
			with self.assertRaises(channex.ChannexRateLimited) as ctx:
				channex.fetch_feed(self.conn())
		self.assertEqual(ctx.exception.retry_after, 60)

	def test_other_error_is_a_short_channex_error(self):
		with patch("requests.request", return_value=_Response(401, {"errors": {"code": "unauthorized",
		                                                                      "title": "x" * 900}})):
			with self.assertRaises(channex.ChannexError) as ctx:
				channex.fetch_feed(self.conn())
		self.assertNotIsInstance(ctx.exception, channex.ChannexRateLimited)
		self.assertEqual(ctx.exception.status, 401)
		self.assertLessEqual(len(ctx.exception.detail), 300)

	def test_ack_posts_to_the_revision(self):
		with patch("requests.request", return_value=_Response(200, {"meta": {"message": "Success"}})) as req:
			channex.ack_revision(self.conn(), "r1")
		self.assertEqual(req.call_args[0][:2], ("POST", "http://channex.test/api/v1/booking_revisions/r1/ack"))

	def test_fetch_revision_returns_its_attributes(self):
		body = {"data": {"type": "booking_revision", "id": "r1", "attributes": {"status": "new"}}}
		with patch("requests.request", return_value=_Response(200, body)) as req:
			rev = channex.fetch_revision(self.conn(), "r1")
		self.assertEqual(rev, {"id": "r1", "status": "new"})
		self.assertEqual(req.call_args[0][1], "http://channex.test/api/v1/booking_revisions/r1")


class FakeChannex:
	"""Channex's booking_revisions API in memory, standing in for
	channex._request. Records every call as (method, path, params) and, in the
	shared order list, every ack next to the test's commits."""

	def __init__(self, order: list):
		self.revisions: dict[str, dict] = {}
		self.acked: set[str] = set()
		self.calls: list[tuple] = []
		self.order = order
		self.failures: dict[tuple, list] = {}

	def serve(self, rev: dict) -> None:
		"""Put a revision in the feed (again, unacked, if it was acked)."""
		self.revisions[rev["id"]] = copy.deepcopy(rev)
		self.acked.discard(rev["id"])

	def fail(self, method: str, path: str, exc: Exception, times: int = 1) -> None:
		self.failures.setdefault((method, path), []).extend([exc] * times)

	def acks(self) -> list[str]:
		return [p.split("/")[1] for m, p, _ in self.calls if m == "POST" and p.endswith("/ack")]

	def __call__(self, conn, method, path, *, params=None, payload=None):
		self.calls.append((method, path, params))
		if method == "POST" and path.endswith("/ack"):
			self.order.append(("ack", path.split("/")[1]))
		pending = self.failures.get((method, path))
		if pending:
			raise pending.pop(0)
		if method == "GET" and path == "booking_revisions/feed":
			data = [{"type": "booking_revision", "id": rid, "attributes": copy.deepcopy(r)}
			        for rid, r in self.revisions.items() if rid not in self.acked]
			page = int((params or {}).get("pagination[page]") or 1)
			limit = int((params or {}).get("pagination[limit]") or 10)
			return {"meta": {"page": page, "limit": limit, "total": len(data)},
			        "data": data[(page - 1) * limit:page * limit]}
		if method == "POST" and path.endswith("/ack"):
			self.acked.add(path.split("/")[1])
			return {"meta": {"message": "Success"}}
		if method == "GET" and path.startswith("booking_revisions/"):
			rid = path.split("/")[1]
			return {"data": {"type": "booking_revision", "id": rid,
			                 "attributes": copy.deepcopy(self.revisions[rid])}}
		raise AssertionError(f"FakeChannex: unexpected {method} {path}")


class _ChannexConnectionMixin:
	def setUp(self):
		frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- test fixture
		frappe.local.lang = "en"
		self.property = frappe.get_doc({"doctype": "Property",
			"property_name": "TEST CHX " + frappe.generate_hash(length=8),
			"country": "Uruguay", "currency": "USD"}).insert(ignore_permissions=True).name
		self.room_type = frappe.get_doc({"doctype": "Room Type", "property": self.property,
			"room_type_code": "STD", "room_type_name": "Standard", "base_price": 100,
			"adults_capacity": 2}).insert(ignore_permissions=True).name
		for number in ("101", "102"):
			frappe.get_doc({"doctype": "Room", "property": self.property,
				"room_type": self.room_type, "room_number": number}).insert(ignore_permissions=True)
		self.conn = frappe.get_doc({"doctype": "Channel Manager Connection", "property": self.property,
			"provider": "Channex", "active": 1, "external_property_id": "prop-ut",
			"webhook_secret": "ut-secret"}).insert(ignore_permissions=True)
		frappe.get_doc({"doctype": "Channel Room Mapping", "connection": self.conn.name,
			"room_type": self.room_type, "external_room_id": "rt-std"}).insert(ignore_permissions=True)
		# connection names come back after each test's rollback; their cache keys must not
		frappe.cache.delete_value(f"channex_pause::{self.conn.name}")
		frappe.cache.delete_value(f"channex_feed_error::{self.conn.name}")


class ChannexFeedTestCase(_ChannexConnectionMixin, IntegrationTestCase):
	def setUp(self):
		super().setUp()
		self.order: list = []
		self.fake = FakeChannex(self.order)

	def rev(self, code=None, status="new", nights=1, rooms=None, phone="+598 99 765 432", **kw) -> dict:
		tag = frappe.generate_hash(length=8)
		code = code or "UT-" + tag
		arrival, departure = nowdate(), str(add_days(nowdate(), nights))
		days = {str(add_days(nowdate(), i)): "100.00" for i in range(nights)}
		rev = {"id": "rev-" + frappe.generate_hash(length=12), "property_id": "prop-ut",
			"booking_id": "book-" + code, "unique_id": "BDC-" + code, "ota_reservation_code": code,
			"ota_name": "Booking.com", "status": status, "arrival_date": arrival,
			"departure_date": departure, "arrival_hour": "15:00",
			"amount": f"{100 * nights:.2f}", "currency": "USD", "ota_commission": "15.00",
			"notes": "Quiet room please", "inserted_at": "2026-11-16T03:00:00.000000",
			"customer": {"name": "Ana", "surname": "Prueba", "phone": phone,
			             "mail": f"ana-{tag}@example.test"},
			"services": [], "guarantee": {"card_number": "4111111111111111", "cvv": "123"},
			"rooms": rooms or [{"checkin_date": arrival, "checkout_date": departure,
				"room_type_id": "rt-std", "rate_plan_id": "rp-std", "amount": f"{100 * nights:.2f}",
				"days": days, "occupancy": {"adults": 2, "children": 0, "infants": 0}}]}
		rev.update(kw)
		return rev

	def pull(self):
		"""One pull_feed pass as the worker runs it, against FakeChannex. Each
		commit is a savepoint (and an entry in self.order with the reservations
		that exist at that moment); a bare rollback goes back to the last one."""
		state = {"sp": "chx_" + frappe.generate_hash(length=8)}
		frappe.db.savepoint(state["sp"])
		rollback = frappe.db.rollback

		def worker_commit(*args, **kwargs):
			self.order.append(("commit", frappe.db.count("Reservation", {"property": self.property})))
			state["sp"] = "chx_" + frappe.generate_hash(length=8)
			frappe.db.savepoint(state["sp"])

		def worker_rollback(*args, **kwargs):
			if args or kwargs:
				return rollback(*args, **kwargs)
			self.order.append(("rollback",))
			return rollback(save_point=state["sp"])

		with patch.object(frappe.db, "commit", side_effect=worker_commit), \
		     patch.object(frappe.db, "rollback", side_effect=worker_rollback), \
		     patch.object(channex, "_request", side_effect=self.fake):
			return cm.pull_feed(self.conn.name)

	def reservations(self, code) -> list[dict]:
		return frappe.get_all("Reservation", filters={"property": self.property,
			"ota_ref": ("like", code + "%")}, fields=["name", "status", "ota_ref", "check_out_date",
			"guest", "special_requests"], order_by="ota_ref asc")

	def row(self, rev) -> "frappe.model.document.Document":
		return frappe.get_doc("Channel Booking Revision", rev["id"])

	def sold_out(self):
		guest = frappe.get_doc({"doctype": "Guest", "first_name": "Walk In"}).insert(ignore_permissions=True).name
		for _ in range(2):
			frappe.get_doc({"doctype": "Reservation", "property": self.property,
				"room_type": self.room_type, "guest": guest, "status": "Confirmed",
				"check_in_date": nowdate(), "check_out_date": add_days(nowdate(), 1),
				"adults": 2}).insert(ignore_permissions=True)

	def test_revision_row_rejects_a_duplicate_revision_id(self):
		row = {"doctype": "Channel Booking Revision", "connection": self.conn.name,
			"revision_id": "rev-dup-" + frappe.generate_hash(length=8), "booking_id": "b"}
		frappe.get_doc(dict(row)).insert(ignore_permissions=True)
		with self.assertRaises(frappe.DuplicateEntryError):
			frappe.get_doc(dict(row)).insert(ignore_permissions=True)

	def test_new_revision_books_commits_then_acks_once(self):
		rev = self.rev()
		self.fake.serve(rev)
		out = self.pull()
		self.assertEqual(out, {"acked": 1, "failed": 0, "skipped": 0})
		res = self.reservations(rev["ota_reservation_code"])
		self.assertEqual([(r.status, r.ota_ref) for r in res], [("Confirmed", rev["ota_reservation_code"])])
		self.assertEqual(self.fake.acks(), [rev["id"]])
		ack_at = self.order.index(("ack", rev["id"]))
		self.assertIn(("commit", 1), self.order[:ack_at], self.order)
		row = self.row(rev)
		self.assertEqual(row.status, "Acked")
		self.assertTrue(row.applied_at and row.acked_at)
		self.assertEqual(row.booking_id, rev["booking_id"])
		self.assertEqual(json.loads(row.results)[0]["result"], "booked")
		# the feed is empty now: nothing more to do
		self.assertEqual(self.pull(), {"acked": 0, "failed": 0, "skipped": 0})
		self.assertEqual(self.fake.acks(), [rev["id"]])

	def test_redelivered_revision_is_applied_once_and_acked_again(self):
		rev = self.rev()
		self.fake.serve(rev)
		self.fake.fail("POST", f"booking_revisions/{rev['id']}/ack", channex.ChannexError(500, "boom"))
		with patch.object(cm, "_apply_event", wraps=cm._apply_event) as spy:
			self.pull()
			self.assertEqual(self.row(rev).status, "Applied")
			self.pull()
		self.assertEqual(spy.call_count, 1)
		self.assertEqual(len(self.reservations(rev["ota_reservation_code"])), 1)
		self.assertEqual(self.fake.acks(), [rev["id"], rev["id"]])
		self.assertEqual(self.row(rev).status, "Acked")
		self.assertEqual(self.row(rev).attempts, 2)

	def test_failed_revision_is_kept_unacked_with_a_clean_error_log(self):
		rev = self.rev(phone="+598 99 765 432")
		self.fake.serve(rev)
		before = frappe.db.count("Error Log")
		with patch.object(cm, "_apply_event", side_effect=RuntimeError("boom")):
			out = self.pull()
		self.assertEqual(out, {"acked": 0, "failed": 1, "skipped": 0})
		self.assertEqual(self.fake.acks(), [])
		row = self.row(rev)
		self.assertEqual((row.status, row.attempts), ("Failed", 1))
		self.assertIn("RuntimeError", row.last_error)
		logs = frappe.get_all("Error Log", filters={"method": ("like", "Channex revision%")},
			fields=["method", "error"], order_by="creation desc", limit=1)
		self.assertGreater(frappe.db.count("Error Log"), before)
		self.assertTrue(logs and logs[0].method.startswith("Channex revision"), logs)
		self.assertIn(rev["id"], logs[0].method)
		for secret in ("765 432", "765432", rev["customer"]["mail"], "4111111111111111", "Prueba"):
			self.assertNotIn(secret, logs[0].error)
		# next pass, without the failure: applied and acked
		self.assertEqual(self.pull(), {"acked": 1, "failed": 0, "skipped": 0})
		self.assertEqual(len(self.reservations(rev["ota_reservation_code"])), 1)
		self.assertEqual(self.row(rev).status, "Acked")

	def test_sold_out_revision_is_requested_and_acked(self):
		self.sold_out()
		rev = self.rev()
		self.fake.serve(rev)
		self.assertEqual(self.pull(), {"acked": 1, "failed": 0, "skipped": 0})
		res = self.reservations(rev["ota_reservation_code"])
		self.assertEqual([r.status for r in res], ["Requested"])
		self.assertIn("OTA overbooking — resolve", res[0].special_requests)
		self.assertEqual(self.fake.acks(), [rev["id"]])

	def test_unmapped_room_is_a_failure_never_acked(self):
		rev = self.rev()
		rev["rooms"][0]["room_type_id"] = "rt-nobody-mapped"
		self.fake.serve(rev)
		self.assertEqual(self.pull(), {"acked": 0, "failed": 1, "skipped": 0})
		self.assertEqual(self.reservations(rev["ota_reservation_code"]), [])
		self.assertEqual(self.fake.acks(), [])
		self.assertEqual(self.row(rev).status, "Failed")
		self.assertIn("rt-nobody-mapped", self.row(rev).last_error)

	# ── HR-382: an Airbnb listing of the host's own account leaves no trace ──

	def airbnb(self, status="new", room_type_id=None, **kw) -> dict:
		"""An Airbnb revision as Channex sends it: a code like "HM…", no
		payment data, and room_type_id null when the listing is not mapped."""
		rev = self.rev(code="HM" + frappe.generate_hash(length=8).upper(), status=status,
		               ota_name="Airbnb", payment_collect=None, payment_type=None, **kw)
		rev["unique_id"] = "ABB-" + rev["ota_reservation_code"]
		rev["rooms"][0]["room_type_id"] = room_type_id
		rev["rooms"][0]["rate_plan_id"] = "rp-std" if room_type_id else None
		return rev

	def stay(self, code, channel="Airbnb") -> str:
		"""A stay keyed from the sheet with the platform's code (RES-2026-00004's case)."""
		guest = frappe.get_doc({"doctype": "Guest", "first_name": "Planilla"}).insert(ignore_permissions=True).name
		return frappe.get_doc({"doctype": "Reservation", "property": self.property,
			"room_type": self.room_type, "guest": guest, "status": "Confirmed",
			"source": "OTA", "channel": channel, "ota_ref": code,
			"check_in_date": add_days(nowdate(), 20), "check_out_date": add_days(nowdate(), 22),
			"adults": 2}).insert(ignore_permissions=True).name

	def assert_no_trace(self, rev, errors_before):
		code, mail = rev["ota_reservation_code"], rev["customer"]["mail"]
		self.assertEqual(self.reservations(code), [])
		self.assertEqual(frappe.db.count("Guest", {"email": mail}), 0)
		self.assertFalse(frappe.db.exists("Channel Booking Revision", rev["id"]))
		self.assertEqual(frappe.db.count("Error Log"), errors_before)

	def test_an_unmapped_airbnb_listing_is_acked_with_no_trace(self):
		for status in ("new", "cancelled"):  # (f1) and (f2)
			rev = self.airbnb(status=status)
			self.fake.serve(rev)
			before, acks = frappe.db.count("Error Log"), len(self.fake.acks())
			logger = frappe.logger("kamra.channex")
			with patch.object(logger, "info") as info:
				out = self.pull()
			self.assertEqual(out, {"acked": 0, "failed": 0, "skipped": 0, "ignored": 1}, status)
			self.assertEqual(self.fake.acks()[acks:], [rev["id"]], status)
			self.assert_no_trace(rev, before)
			logged = " ".join(str(c) for c in info.call_args_list)
			self.assertIn(rev["id"][:8], logged)
			for secret in (rev["ota_reservation_code"], rev["customer"]["mail"], "Ana", "Prueba"):
				self.assertNotIn(secret, logged, status)

	def test_a_booking_com_revision_with_no_room_still_fails_unacked(self):  # (f3)
		rev = self.rev(ota_name="BookingCom")
		rev["rooms"][0]["room_type_id"] = None
		self.fake.serve(rev)
		self.assertEqual(self.pull(), {"acked": 0, "failed": 1, "skipped": 0})
		self.assertEqual(self.fake.acks(), [])
		self.assertEqual(self.row(rev).status, "Failed")

	def test_a_hotel_airbnb_booking_moved_to_an_unmapped_listing_still_fails(self):  # (f4)
		rev = self.airbnb(status="modified")
		self.stay(rev["ota_reservation_code"])
		self.fake.serve(rev)
		self.assertEqual(self.pull(), {"acked": 0, "failed": 1, "skipped": 0})
		self.assertEqual(self.fake.acks(), [])
		self.assertEqual(self.row(rev).status, "Failed")

	def test_a_mapped_airbnb_booking_already_on_the_sheet_is_not_duplicated(self):  # (f5)
		rev = self.airbnb(room_type_id="rt-std")
		res = self.stay(rev["ota_reservation_code"])
		self.fake.serve(rev)
		self.assertEqual(self.pull(), {"acked": 1, "failed": 0, "skipped": 0})
		self.assertEqual(json.loads(self.row(rev).results)[0]["result"], "duplicate_ignored")
		self.assertEqual([r.name for r in self.reservations(rev["ota_reservation_code"])], [res])

	def test_new_modified_cancelled_in_one_pass_in_order(self):
		code = "UT-SEQ-" + frappe.generate_hash(length=6)
		new, mod, cancel = self.rev(code=code), self.rev(code=code, status="modified", nights=2), \
			self.rev(code=code, status="cancelled")
		for r in (new, mod, cancel):
			self.fake.serve(r)
		self.assertEqual(self.pull(), {"acked": 3, "failed": 0, "skipped": 0})
		res = self.reservations(code)
		self.assertEqual([r.status for r in res], ["Cancelled"])
		self.assertEqual(str(res[0].check_out_date), str(add_days(nowdate(), 2)))
		self.assertEqual(self.fake.acks(), [new["id"], mod["id"], cancel["id"]])

	# ── HR-445: what the platform already agreed with the guest always gets in ──

	def superior(self):
		"""A second room type with one room, "SUP" 201, mapped as rt-sup."""
		rt = frappe.get_doc({"doctype": "Room Type", "property": self.property, "room_type_code": "SUP",
			"room_type_name": "Superior", "base_price": 150, "adults_capacity": 2}).insert(ignore_permissions=True).name
		room = frappe.get_doc({"doctype": "Room", "property": self.property, "room_type": rt,
			"room_number": "201"}).insert(ignore_permissions=True).name
		frappe.get_doc({"doctype": "Channel Room Mapping", "connection": self.conn.name,
			"room_type": rt, "external_room_id": "rt-sup"}).insert(ignore_permissions=True)
		return rt, room

	def deliver(self, *revs):
		for r in revs:
			self.fake.serve(r)
		return self.pull()

	def stay_of(self, code):
		return frappe.get_doc("Reservation", {"property": self.property, "ota_ref": code})

	def number(self, room_number):
		return frappe.db.get_value("Room", {"property": self.property, "room_number": room_number})

	def change(self, code, start=0, nights=1, room_type_id="rt-std", adults=2, **kw):
		"""A modified revision of `code` for [today + start, + nights)."""
		rev = self.rev(code=code, status=kw.pop("status", "modified"), **kw)
		ci, co = str(add_days(nowdate(), start)), str(add_days(nowdate(), start + nights))
		rev.update(arrival_date=ci, departure_date=co, amount=f"{100 * nights:.2f}", rooms=[dict(
			rev["rooms"][0], checkin_date=ci, checkout_date=co, room_type_id=room_type_id,
			amount=f"{100 * nights:.2f}", days={str(add_days(ci, i)): "100.00" for i in range(nights)},
			occupancy={"adults": adults, "children": 0, "infants": 0})])
		return rev

	def put(self, code, **values):
		doc = self.stay_of(code)
		doc.update(values)
		# under tests Frappe keeps no history unless asked to, and the desk's
		# change of category is read from it
		doc.save(ignore_permissions=True, ignore_version=False)
		return doc.name

	def bells(self, name) -> str:
		return " | ".join(frappe.get_all("Kamra Notification", filters={"reference_name": name}, pluck="subject"))

	def test_a_cancel_gets_in_past_a_change_that_cannot(self):
		code = "UT-PAST-" + frappe.generate_hash(length=6)
		stuck = self.change(code, adults=1, room_type_id="rt-nobody-mapped")
		self.assertEqual(self.deliver(self.rev(code=code), stuck), {"acked": 1, "failed": 1, "skipped": 0})
		self.pull()
		# the desk is told once, with the booking's number, and not once a minute
		self.assertEqual(frappe.db.count("Kamra Notification", {"reference_name": stuck["id"]}), 1)
		self.assertIn(code, self.bells(stuck["id"]))
		cancel = self.rev(code=code, status="cancelled")
		self.assertEqual(self.deliver(cancel), {"acked": 1, "failed": 1, "skipped": 0})
		self.assertEqual(self.stay_of(code).status, "Cancelled")
		# it counts as acked at once: Channex may not give it again (30 minutes)
		self.assertEqual((self.row(stuck).status, self.row(stuck).acked_at), ("Acked", None))
		# the stuck change is out of date: acked, never applied
		self.assertEqual(self.pull(), {"acked": 1, "failed": 0, "skipped": 0})
		self.assertEqual(self.fake.acks()[-2:], [cancel["id"], stuck["id"]])
		self.assertEqual(json.loads(self.row(stuck).results)[0]["result"], "replaced")
		self.assertEqual(self.stay_of(code).adults, 2)

	def test_a_new_booking_that_failed_does_not_come_back_after_its_cancel(self):
		code = "UT-GONE-" + frappe.generate_hash(length=6)
		new, real = self.rev(code=code), cm._apply_event

		def flaky(conn, e, *a, **k):
			if e["event"] == "book":
				raise RuntimeError("a bad minute")
			return real(conn, e, *a, **k)

		with patch.object(cm, "_apply_event", side_effect=flaky):
			self.deliver(new, self.rev(code=code, status="cancelled"))
		self.assertEqual(self.bells(new["id"]), "")  # an error that may pass on its own waits for the third try
		self.pull()
		self.assertEqual(self.reservations(code), [])
		self.assertEqual(self.row(new).status, "Acked")

	def test_a_change_keeps_the_room_and_category_the_hotel_chose(self):
		"""Moved by the hotel to another category, with the field or, for a
		booking from before it, with its history."""
		sup, room = self.superior()
		for i, forget in enumerate((False, True)):
			with self.subTest(from_history=forget):
				code = "UT-UP-" + frappe.generate_hash(length=6)
				start = 10 * (i + 1)
				self.deliver(self.change(code, start, 2, status="new"))
				self.put(code, room_type=sup, room=room)
				if forget:
					frappe.db.set_value("Reservation", self.stay_of(code).name, "ota_room_type", None)
				self.assertEqual(self.deliver(self.change(code, start, 3, arrival_hour="22:00")),
				                 {"acked": 1, "failed": 0, "skipped": 0})
				doc = self.stay_of(code)
				self.assertEqual((doc.status, doc.room_type, doc.room, doc.nights, float(doc.amount_after_tax)),
				                 ("Confirmed", sup, room, 3, 300.0))
				self.assertIn("22:00", doc.special_requests)
				self.deliver(self.rev(code=code, status="cancelled"))
				self.assertEqual(self.stay_of(code).status, "Cancelled")

	def test_new_dates_after_a_room_swap_keep_the_swapped_room(self):
		"""Two guests swapped rooms (kamra.room_swap): the platform's later change of dates does not undo it."""
		from kamra.room_swap import swap_rooms
		sup, room = self.superior()
		a, b = ("UT-SWAP-" + frappe.generate_hash(length=6) for _ in range(2))
		self.deliver(self.change(a, 10, 2, status="new"), self.change(b, 10, 2, "rt-sup", status="new"))
		std = self.number("101")
		one, two = self.put(a, room=std), self.put(b, room=room)
		swap_rooms(one, two, std, room)
		self.assertEqual(self.deliver(self.change(a, 10, 3)), {"acked": 1, "failed": 0, "skipped": 0})
		doc, other = self.stay_of(a), self.stay_of(b)
		self.assertEqual((doc.status, doc.room_type, doc.room, doc.nights, float(doc.amount_after_tax)),
		                 ("Confirmed", sup, room, 3, 300.0))
		self.assertEqual((other.room_type, other.room, float(other.amount_after_tax)), (self.room_type, std, 200.0))

	def test_a_category_the_platform_changed_drops_the_old_number(self):
		sup, _room = self.superior()
		code = "UT-TYPE-" + frappe.generate_hash(length=6)
		self.deliver(self.change(code, 10, 2, status="new"))
		name = self.put(code, room=self.number("101"))
		self.assertEqual(self.deliver(self.change(code, 10, 2, "rt-sup")), {"acked": 1, "failed": 0, "skipped": 0})
		doc = self.stay_of(code)
		self.assertEqual((doc.status, doc.room_type, doc.room or None, doc.ota_room_type),
		                 ("Confirmed", sup, None, sup))
		self.assertIn("Superior", self.bells(name))

	def test_new_dates_with_its_room_taken_stay_confirmed_without_a_number(self):
		a, b = ("UT-TAKEN-" + frappe.generate_hash(length=6) for _ in range(2))
		self.deliver(self.change(a, 10, 2, status="new"), self.change(b, 12, 2, status="new"))
		room = self.number("101")
		name = self.put(a, room=room)
		self.put(b, room=room)
		self.deliver(self.change(a, 10, 3))
		doc = self.stay_of(a)
		self.assertEqual((doc.status, doc.room or None, doc.nights), ("Confirmed", None, 3))
		self.assertEqual(cm._sellable_by_night(self.property, self.room_type, add_days(nowdate(), 12),
		                                       add_days(nowdate(), 13)), [0])
		self.assertIn("101", self.bells(name))

	def test_only_the_room_that_does_not_fit_waits(self):
		self.superior()
		code = "UT-ADD-" + frappe.generate_hash(length=6)
		one = self.change(code, 10, 2)["rooms"][0]
		sup = dict(one, room_type_id="rt-sup")
		self.deliver(self.change("UT-ADD-X" + code, 10, 2, "rt-sup", status="new"),
		             self.rev(code=code, rooms=[one, dict(one)]))
		self.deliver(self.rev(code=code, status="modified", rooms=[one, dict(one), sup]))
		self.assertEqual([r.status for r in self.reservations(code)], ["Confirmed", "Confirmed", "Requested"])

	def test_dropping_the_first_of_two_rooms_keeps_the_other(self):
		sup, room = self.superior()
		code = "UT-DROP-" + frappe.generate_hash(length=6)
		one = self.change(code, 10, 2)["rooms"][0]
		self.deliver(self.rev(code=code, rooms=[one, dict(one, room_type_id="rt-sup")]))
		kept = self.put(code + "-1", room=room)
		self.deliver(self.change(code, 10, 2, "rt-sup"))
		doc = self.stay_of(code)
		self.assertEqual((doc.name, doc.status, doc.room_type, doc.room), (kept, "Confirmed", sup, room))
		self.assertEqual(self.stay_of(code + "-0").status, "Cancelled")

	def in_house(self, code, room, nights=1, room_type_id="rt-std"):
		# a country with no check-in rules of its own
		frappe.db.set_value("Property", self.property, "country", "Uganda")
		self.deliver(self.change(code, 0, nights, room_type_id, status="new"))
		return self.put(code, room=room, status="Checked In")

	def test_a_guest_in_house_who_extends_keeps_the_room_and_the_arrival_moves(self):
		a, b = ("UT-IN-" + frappe.generate_hash(length=6) for _ in range(2))
		room = self.number("101")
		name = self.in_house(a, room)
		self.deliver(self.change(b, 1, 2, status="new"))
		self.put(b, room=room)
		self.assertEqual(self.deliver(self.change(a, 0, 2)), {"acked": 1, "failed": 0, "skipped": 0})
		doc, other = self.stay_of(a), self.stay_of(b)
		self.assertEqual((doc.status, doc.room, doc.nights), ("Checked In", room, 2))
		self.assertEqual((other.status, other.room), ("Confirmed", self.number("102")))
		self.assertIn(other.name, self.bells(name))
		self.assertIn("102", self.bells(name))

	def test_a_guest_in_house_who_extends_on_a_full_house_stays_and_the_desk_knows(self):
		sup, room = self.superior()
		a, b = ("UT-FULL-" + frappe.generate_hash(length=6) for _ in range(2))
		name = self.in_house(a, room, room_type_id="rt-sup")
		self.deliver(self.change(b, 1, 2, "rt-sup", status="new"))
		self.put(b, room=room)
		self.assertEqual(self.deliver(self.change(a, 0, 2, "rt-sup")), {"acked": 1, "failed": 0, "skipped": 0})
		doc, other = self.stay_of(a), self.stay_of(b)
		self.assertEqual((doc.status, doc.room, doc.nights), ("Checked In", room, 2))
		self.assertEqual((other.status, other.room or None), ("Confirmed", None))
		self.assertEqual(cm._sellable_by_night(self.property, sup, nowdate(), add_days(nowdate(), 3)), [0, 0, 0])
		self.assertIn("OVERBOOKED", self.bells(name))
		self.assertIn(other.name, self.bells(name))
		# both can still be worked on while the type is oversold
		self.put(a, special_requests="Extra towels")
		self.put(b, eta="20:00")

	def waiting(self, status, room, start=1, nights=1):
		"""A booking of the desk that waits for its payment, with its room."""
		return frappe.get_doc({"doctype": "Reservation", "property": self.property, "room": room, "status": status,
			"room_type": frappe.db.get_value("Room", room, "room_type"), "adults": 2,
			"guest": frappe.get_doc({"doctype": "Guest", "first_name": "Waits"}).insert(ignore_permissions=True).name,
			"check_in_date": add_days(nowdate(), start), "check_out_date": add_days(nowdate(), start + nights),
		}).insert(ignore_permissions=True).name

	def pays(self, name):
		"""Its payment link is paid: (status, advance paid, room)."""
		from kamra.folio import open_folio
		from kamra.payments import settle_payment_link
		folio = open_folio(frappe.get_doc("Reservation", name))
		self.assertTrue(settle_payment_link(folio, "link-" + name, 50, reference="pay-" + name))
		self.assertEqual(frappe.db.count("Folio Payment", {"parent": folio, "reference": "pay-" + name}), 1)
		return frappe.db.get_value("Reservation", name, ["status", "advance_paid", "room"])

	def test_a_booking_that_waits_for_its_payment_gives_way_and_its_payment_confirms_it(self):
		sup, only = self.superior()
		free = frappe.get_doc({"doctype": "Room", "property": self.property, "room_type": self.room_type,
			"room_number": "103"}).insert(ignore_permissions=True).name
		for i, status in enumerate(("Pending Payment", "Held")):
			with self.subTest(status, room="another is free"):
				frappe.db.savepoint("gives_way")
				a, room = f"UT-WAIT-{i}-" + frappe.generate_hash(length=6), self.number("101")
				name = self.in_house(a, room)
				other, third = self.waiting(status, room), self.waiting(status, self.number("102"))
				self.assertEqual(self.deliver(self.change(a, 0, 2))["failed"], 0)
				self.assertEqual((self.stay_of(a).room, self.stay_of(a).nights), (room, 2))
				self.assertEqual(frappe.db.get_value("Reservation", other, ["status", "room"]), (status, free))
				self.assertEqual(frappe.db.get_value("Reservation", third, "room"), self.number("102"))
				self.assertIn(f"{other} had that room and now has room 103", self.bells(name))
				self.assertNotIn("OVERBOOKED", self.bells(name))
				self.assertEqual(self.pays(other), ("Confirmed", 50, free))
				frappe.db.rollback(save_point="gives_way")
			with self.subTest(status, room="none is free"):
				frappe.db.savepoint("gives_way")
				a = f"UT-NONE-{i}-" + frappe.generate_hash(length=6)
				name = self.in_house(a, only, room_type_id="rt-sup")
				other = self.waiting(status, only)
				self.assertEqual(self.deliver(self.change(a, 0, 2, "rt-sup"))["failed"], 0)
				self.assertEqual((self.stay_of(a).room, self.stay_of(a).nights), (only, 2))
				self.assertEqual(frappe.db.get_value("Reservation", other, ["status", "room"]), (status, None))
				self.assertIn("OVERBOOKED", self.bells(name))
				self.assertIn(f"{other} had that room and is left without one", self.bells(name))
				self.assertEqual(self.pays(other), ("Confirmed", 50, None))
				frappe.db.rollback(save_point="gives_way")

	def test_a_payment_gets_in_when_the_room_is_not_free_any_more(self):
		room = self.number("101")
		for i, status in enumerate(("Pending Payment", "Held")):
			with self.subTest(status):
				other = self.waiting(status, self.number("102"), start=5 * i + 1)
				self.waiting("Confirmed", room, start=5 * i + 1)
				frappe.db.set_value("Reservation", other, "room", room)  # however it came to be
				self.assertEqual(self.pays(other), ("Confirmed", 50, None))
				self.assertEqual(self.bells(other).count("sin número de habitación. Asígnele otra."), 1)

	def test_a_guest_in_house_stays_in_house_whatever_the_platform_changes(self):
		self.superior()
		code = "UT-STAY-" + frappe.generate_hash(length=6)
		room = self.number("101")
		name = self.in_house(code, room, nights=2)
		for rev in (self.change(code, 0, 2, "rt-sup"), self.change(code, 0, 2, "rt-sup", currency="EUR"),
		            self.rev(code=code, status="cancelled")):
			before = len(self.bells(name))
			self.assertEqual(self.deliver(rev)["failed"], 0)
			doc = self.stay_of(code)
			self.assertEqual((doc.status, doc.room, doc.room_type, float(doc.amount_after_tax)),
			                 ("Checked In", room, self.room_type, 200.0))
			self.assertGreater(len(self.bells(name)), before)

	# ── HR-451: what the desk did is not undone by the platform ──

	def forget(self, name):
		"""As a booking from before what the platform sent was kept."""
		frappe.db.set_value("Reservation", name, "ota_sent", None, update_modified=False)

	def state(self, code, start=0, nights=8):
		doc = self.stay_of(code)
		return (doc.status, doc.room or None, str(doc.check_in_date), str(doc.check_out_date), doc.adults,
		        float(doc.amount_after_tax), [(str(r.stay_date), float(r.rate)) for r in doc.stay_night_rows()],
		        cm._sellable_by_night(self.property, self.room_type, add_days(nowdate(), start),
		                              add_days(nowdate(), start + nights)))

	def test_a_note_of_the_platform_undoes_nothing_the_desk_changed(self):
		"""Extended, cut short or moved by the desk, with the guest still to come
		and in house (an early arrival too): then the platform sends the whole
		booking again because the guest wrote a note."""
		frappe.db.set_value("Property", self.property, {"whole_price_follows_dates": 1, "country": "Uganda"})
		room = self.number("101")
		for forget in (False, True):
			for what, start, desk in (
					("extended", 10, {"check_out_date": 15, "adults": 1}), ("cut short", 10, {"check_out_date": 12}),
					("moved", 10, {"check_in_date": 12, "check_out_date": 15}),
					("in house, extended", 0, {"check_out_date": 5}), ("in house, cut short", 0, {"check_out_date": 2}),
					("in house, came a day early", 1, {"check_in_date": 0})):
				with self.subTest(what, from_history=forget):
					code = "UT-DESK-" + frappe.generate_hash(length=6)
					self.deliver(self.change(code, start, 3, status="new"))
					name = self.put(code, room=room)
					self.put(code, special_requests="Quiet room please\nArrival time: 15:00\nCot confirmed by the desk", **{
						k: v if k == "adults" else add_days(nowdate(), v) for k, v in desk.items()})
					if what.startswith("in house"):
						self.put(code, status="Checked In")
					if forget:
						self.forget(name)
					before = self.state(code, start)
					self.assertEqual(self.deliver(self.change(code, start, 3, notes="We bring a bike"))["failed"], 0)
					self.assertEqual(self.state(code, start), before)
					notes = self.stay_of(code).special_requests
					self.assertIn("Cot confirmed by the desk", notes)
					self.assertIn("We bring a bike", notes)
					self.assertNotIn("Quiet room", notes)
					self.assertEqual(self.bells(name).count("changed"), 0)
					frappe.db.set_value("Reservation", name, "status", "Cancelled")

	def test_what_the_platform_does_change_gets_in_over_the_desks_and_is_told(self):
		frappe.db.set_value("Property", self.property, {"whole_price_follows_dates": 1, "country": "Uganda"})
		code = "UT-BOTH-" + frappe.generate_hash(length=6)
		self.deliver(self.change(code, 10, 3, status="new"))
		name = self.put(code, check_out_date=add_days(nowdate(), 15))
		before = float(self.stay_of(code).amount_after_tax)
		self.assertGreater(before, 300.0)
		# another price for the same nights: the desk's two nights stay, at theirs
		dearer = self.change(code, 10, 3)
		dearer.update(amount="330.00")
		dearer["rooms"][0].update(amount="330.00", days={d: "110.00" for d in dearer["rooms"][0]["days"]})
		self.deliver(dearer)
		doc = self.stay_of(code)
		self.assertEqual((doc.nights, float(doc.amount_after_tax)), (5, before + 30))
		self.assertNotIn("what the hotel had", self.bells(name))
		# the departure, which the desk had changed too: the platform's, told once
		told = self.bells(name).count("changed")
		self.deliver(self.change(code, 10, 4))
		doc = self.stay_of(code)
		self.assertEqual((doc.nights, float(doc.amount_after_tax)), (4, 400.0))
		self.assertIn("what the hotel had on this booking. Check-out", self.bells(name))
		self.assertIn("Total: ", self.bells(name))
		self.assertEqual(self.bells(name).count("changed"), told + 1)

	def test_in_house_the_arrival_never_moves_and_a_shorter_stay_is_told(self):
		code = "UT-SHORT-" + frappe.generate_hash(length=6)
		name = self.in_house(code, self.number("101"), nights=4)
		self.deliver(self.change(code, 0, 2))
		doc = self.stay_of(code)
		self.assertEqual((doc.status, doc.nights, float(doc.amount_after_tax)), ("Checked In", 2, 200.0))
		self.assertIn("Check-out", self.bells(name))
		self.deliver(self.change(code, 1, 3))  # arrives tomorrow, says the platform
		doc = self.stay_of(code)
		self.assertEqual((str(doc.check_in_date), doc.nights), (nowdate(), 4))
		self.assertIn("Check-in", self.bells(name))

	def test_a_change_after_the_guest_left_touches_nothing_and_is_told(self):
		code = "UT-LEFT-" + frappe.generate_hash(length=6)
		name = self.in_house(code, self.number("101"), nights=2)
		frappe.db.set_value("Reservation", name, "status", "Checked Out")
		before = self.state(code)
		self.deliver(self.change(code, 0, 2, notes="Thanks"))
		self.assertNotIn("changed", self.bells(name))
		self.assertEqual(self.deliver(self.change(code, 0, 4)), {"acked": 1, "failed": 0, "skipped": 0})
		self.assertEqual(self.state(code), before)
		self.assertIn("after the guest left", self.bells(name))

	def test_a_sale_kamra_would_refuse_gets_in_and_the_desk_knows(self):
		"""Too many guests, the arrival of yesterday, a blacklisted number."""
		frappe.db.set_value("Property", self.property, "country", "Uganda")  # the desk's language: English
		crowd, late, listed = ("UT-SOLD-" + frappe.generate_hash(length=6) for _ in range(3))
		self.assertEqual(self.deliver(self.change(crowd, 10, 2, adults=5, status="new"),
		                              self.change(late, -1, 2, status="new")), {"acked": 2, "failed": 0, "skipped": 0})
		self.assertEqual([(self.stay_of(c).status, self.stay_of(c).adults) for c in (crowd, late)],
		                 [("Confirmed", 5), ("Confirmed", 2)])
		self.assertEqual(cm._sellable_by_night(self.property, self.room_type, add_days(nowdate(), 10),
		                                       add_days(nowdate(), 11)), [1])
		self.assertIn("already sold", self.bells(self.stay_of(crowd).name))
		self.assertIn("already sold", self.bells(self.stay_of(late).name))
		# a change that brings too many guests, too
		self.deliver(self.change(late, -1, 3, adults=5))
		self.assertEqual((self.stay_of(late).adults, self.stay_of(late).nights), (5, 3))
		frappe.get_doc({"doctype": "Guest", "first_name": "Listed", "phone": "+59899111222",
			"blacklisted": 1}).insert(ignore_permissions=True)
		self.assertEqual(self.deliver(self.change(listed, 10, 2, status="new", phone="+598 99 111 222"))["failed"], 0)
		doc = self.stay_of(listed)
		self.assertEqual(doc.status, "Requested")
		self.assertIn("blacklist", self.bells(doc.name))
		self.deliver(self.rev(code=listed, status="cancelled"))
		self.assertEqual(self.stay_of(listed).status, "Cancelled")

	def test_each_booking_is_in_the_name_of_who_stays(self):
		frappe.db.set_value("Property", self.property, "country", "Uganda")  # the desk's language: English
		a, b, two = ("UT-NAME-" + frappe.generate_hash(length=6) for _ in range(3))

		def who(code):
			return self.stay_of(code).guest_name

		def customer(name, surname, phone="+598 99 333 444"):
			return {"name": name, "surname": surname, "phone": phone, "mail": ""}

		# one phone, two people
		self.deliver(self.change(a, 10, 2, status="new", customer=customer("Ana", "Prueba")),
		             self.change(b, 20, 2, status="new", customer=customer("Beto", "Ensayo")))
		self.assertEqual((who(a), who(b)), ("Ana Prueba", "Beto Ensayo"))
		# the platform changes the name: the booking follows, and the desk knows
		name = self.stay_of(a).name
		self.deliver(self.change(a, 10, 2, customer=customer("Carla", "Muestra")))
		self.assertEqual(who(a), "Carla Muestra")
		self.assertIn("Carla Muestra", self.bells(name))
		# the desk wrote the whole name: a later change of the platform keeps it
		full = frappe.get_doc({"doctype": "Guest", "first_name": "Carla Inés", "last_name": "Muestra"}).insert(
			ignore_permissions=True)
		self.put(a, guest=full.name)
		self.deliver(self.change(a, 10, 3, customer=customer("Carla", "Muestra")))
		self.assertEqual(self.stay_of(a).guest, full.name)
		# each room has its own guest
		one = self.change(two, 30, 2)["rooms"][0]
		self.deliver(self.rev(code=two, customer=customer("Dora", "Reserva"), rooms=[
			dict(one, guests=[{"name": "Dora", "surname": "Reserva"}]),
			dict(one, guests=[{"name": "Elías", "surname": "Otro"}])]))
		self.assertEqual((who(two + "-0"), who(two + "-1")), ("Dora Reserva", "Elías Otro"))
		self.assertEqual(self.stay_of(two + "-1").booked_by_name, "Dora Reserva")

	def test_the_papers_of_the_guest_before_leave_with_them(self):
		"""The document, the signature and the online check-in are of who handed
		them in: none is on the booking, or on the bill, of the next guest."""
		import base64
		import io

		from PIL import Image

		from kamra.id_documents import _existing, store_id_document
		code = "UT-PAPERS-" + frappe.generate_hash(length=6)
		self.deliver(self.change(code, 10, 2, status="new"))
		name = self.put(code, precheckin_token="old" + frappe.generate_hash(length=29), precheckin_status="Submitted",
		                precheckin_consent=1, precheckin_signature="data:image/png;base64,AAAA",
		                checkin_steps='{"registration_card": {"state": "done"}, "keys": {"state": "done"}}')
		frappe.db.set_value("Property", self.property, "country", "Uganda")  # the desk's language: English
		photo = io.BytesIO()
		Image.new("RGB", (320, 200), "white").save(photo, format="PNG")
		store_id_document(self.stay_of(code), "data:image/png;base64," + base64.b64encode(photo.getvalue()).decode(), "Guest")
		was = self.stay_of(code)
		self.assertTrue(was.id_document)
		self.deliver(self.change(code, 10, 2, notes="A cot"))  # the same guest keeps them
		self.assertEqual(self.stay_of(code).id_document, was.id_document)
		self.deliver(self.change(code, 10, 2, customer={"name": "Carla", "surname": "Muestra", "phone": "", "mail": ""}))
		doc = self.stay_of(code)
		self.assertEqual((doc.guest_name, doc.precheckin_status), ("Carla Muestra", "Not Started"))
		self.assertNotEqual(doc.precheckin_token, was.precheckin_token)
		for field in ("id_document", "id_document_source", "id_document_on", "id_document_discarded",
		              "precheckin_signature", "precheckin_consent", "precheckin_on"):
			self.assertFalse(doc.get(field), field)
		self.assertEqual(list(json.loads(doc.checkin_steps)), ["keys"])
		self.assertEqual(_existing(name), [])
		self.assertIn("of the guest before were removed", self.bells(name))

	def test_a_room_the_desk_keyed_is_not_one_the_guest_dropped(self):
		from kamra.api import create_booking
		code = "UT-OWN-" + frappe.generate_hash(length=6)
		room = self.change(code, 10, 2)["rooms"][0]
		self.deliver(self.change(code, 10, 2, status="new"))
		create_booking(self.property, self.room_type, str(add_days(nowdate(), 10)), str(add_days(nowdate(), 12)),
		               "Ana Prueba", booked_via="Booking.com", ota_ref=code + "-1", ota_total=200, assign_room=0)
		self.deliver(self.change(code, 10, 2, notes="A cot"))
		self.assertEqual([r.status for r in self.reservations(code)], ["Confirmed", "Confirmed"])
		# one the platform did send is released when it drops it, also from before ota_sent was kept
		for forget in (False, True):
			with self.subTest(from_before=forget):
				two = "UT-SENT-" + frappe.generate_hash(length=6)
				rooms = [dict(room, checkin_date=str(add_days(nowdate(), 20)), checkout_date=str(add_days(nowdate(), 21)),
				              days={str(add_days(nowdate(), 20)): "100.00"}, amount="100.00") for _ in range(2)]
				self.deliver(self.rev(code=two, rooms=rooms))
				if forget:
					for r in self.reservations(two):
						self.forget(r.name)
				self.deliver(self.change(two, 20, 1))
				self.assertEqual(sorted(r.status for r in self.reservations(two)), ["Cancelled", "Confirmed"])
				self.deliver(self.rev(code=two, status="cancelled"))

	def test_the_sale_completes_what_the_desk_keyed_from_its_email(self):
		from kamra.api import create_booking
		sup, _room = self.superior()
		one, two = ("UT-KEYED-" + frappe.generate_hash(length=6) for _ in range(2))

		def key(ref, room_type, **kw):
			return create_booking(self.property, room_type, str(add_days(nowdate(), 10)), str(add_days(nowdate(), 12)),
			                      "Ana Prueba", booked_via="Booking.com", ota_ref=ref, assign_room=0, **kw)["reservation"]

		name = key(one, self.room_type, ota_total=200)
		self.deliver(self.change(one, 10, 2, status="new", payment_collect="ota", payment_type="credit_card"))
		doc = self.stay_of(one)
		self.assertEqual((doc.name, doc.ota_collect, float(doc.amount_after_tax), float(doc.commission_amount)),
		                 (name, "Virtual card", 200.0, 15.0))
		self.assertTrue(frappe.db.get_value("Guest", doc.guest, "phone"))
		self.put(one, check_out_date=add_days(nowdate(), 13))  # and the desk's changes since stay
		self.deliver(self.change(one, 10, 2, notes="Late"))
		self.assertEqual(self.stay_of(one).nights, 3)
		# two rooms, keyed in the other order than the sale has them
		names = {key(two, sup), key(two + "-1", self.room_type)}
		room = self.change(two, 10, 2)["rooms"][0]
		self.deliver(self.rev(code=two, rooms=[room, dict(room, room_type_id="rt-sup")]))
		rows = self.reservations(two)
		self.assertEqual(({r.name for r in rows}, [r.ota_ref for r in rows], {r.status for r in rows}),
		                 (names, [two + "-0", two + "-1"], {"Confirmed"}))
		self.assertEqual([self.stay_of(r.ota_ref).room_type for r in rows], [self.room_type, sup])

	def test_a_blocked_room_takes_no_new_night_but_an_in_house_guest_keeps_it(self):
		from kamra.kamra.doctype.reservation.reservation import InventoryRefused
		a, b = ("UT-BLOCK-" + frappe.generate_hash(length=6) for _ in range(2))
		room = self.number("101")
		name = self.in_house(a, room, nights=2)
		frappe.get_doc({"doctype": "Room Block", "property": self.property, "room": room, "reason": "Maintenance",
			"from_date": add_days(nowdate(), 2), "to_date": add_days(nowdate(), 4)}).insert(ignore_permissions=True)
		self.assertRaises(InventoryRefused, self.put, a, check_out_date=add_days(nowdate(), 3))  # extend over it
		self.deliver(self.change(b, 3, 2, status="new"))
		self.assertRaises(InventoryRefused, self.put, b, room=room)  # move there, or hand it out at check-in
		# the platform already agreed it: the guest stays there and the desk is told
		self.assertEqual(self.deliver(self.change(a, 0, 3))["failed"], 0)
		doc = self.stay_of(a)
		self.assertEqual((doc.status, doc.room, doc.nights), ("Checked In", room, 3))
		self.assertIn("blocked", self.bells(name))
		self.put(a, eta="20:00")  # and can still be worked on
		from kamra.api import _available_rooms_raw
		day = str(add_days(nowdate(), 3))
		self.assertNotIn(room, [r.name for r in _available_rooms_raw(self.property, self.room_type, day, day)])

	def test_the_connection_says_since_when_channex_does_not_answer(self):
		def since():
			return frappe.db.get_value("Channel Manager Connection", self.conn.name, "feed_down_since")
		self.pull()
		self.assertIsNone(since())
		self.fake.fail("GET", "booking_revisions/feed", channex.ChannexError(503, "down"), times=2)
		self.pull()
		first = since()
		self.assertTrue(first)
		self.pull()
		self.assertEqual(since(), first)  # the first one, not the last
		self.pull()
		self.assertIsNone(since())

	def test_two_rooms_are_two_reservations_and_one_cancel_reaches_both(self):
		code = "UT-TWO-" + frappe.generate_hash(length=6)
		room = self.rev()["rooms"][0]
		two = self.rev(code=code, amount="200.00", ota_commission="30.00",
			rooms=[dict(room, amount="100.00"), dict(room, amount="100.00")])
		self.fake.serve(two)
		self.assertEqual(self.pull(), {"acked": 1, "failed": 0, "skipped": 0})
		self.assertEqual([(r.ota_ref, r.status) for r in self.reservations(code)],
			[(code + "-0", "Confirmed"), (code + "-1", "Confirmed")])
		# the platform's one fee is shared by the two (HR-466)
		self.fake.serve(self.rev(code=code, status="cancelled", services=[
			{"type": "Cancellation Fee", "name": "Cancellation Fee", "total_price": "75.01"}]))
		self.assertEqual(self.pull(), {"acked": 1, "failed": 0, "skipped": 0})
		self.assertEqual([r.status for r in self.reservations(code)], ["Cancelled", "Cancelled"])
		fees = [float(frappe.db.get_value("Reservation", r.name, "cancellation_fee")) for r in self.reservations(code)]
		self.assertEqual((round(sum(fees), 2), max(fees) - min(fees) < 0.02), (75.01, True))

	def test_rate_limit_pauses_the_connection(self):
		self.fake.serve(self.rev())
		self.fake.fail("GET", "booking_revisions/feed", channex.ChannexRateLimited(429, "slow down", retry_after=30))
		self.assertEqual(self.pull(), {"paused": 30})
		calls = len(self.fake.calls)
		out = self.pull()
		self.assertIn("paused", out)
		self.assertGreater(out["paused"], 0)
		self.assertEqual(len(self.fake.calls), calls)
		self.assertEqual(self.fake.acks(), [])

	def test_feed_failure_logs_once_an_hour(self):
		self.fake.fail("GET", "booking_revisions/feed", channex.ChannexError(401, "unauthorized"), times=2)
		before = frappe.db.count("Error Log", {"method": f"Channex feed {self.conn.name}"})
		self.pull()
		self.pull()
		self.assertEqual(frappe.db.count("Error Log", {"method": f"Channex feed {self.conn.name}"}), before + 1)

	def test_refused_phone_keeps_the_booking_and_flags_the_contact(self):
		rev = self.rev(phone="abc-123")
		self.fake.serve(rev)
		self.assertEqual(self.pull(), {"acked": 1, "failed": 0, "skipped": 0})
		res = self.reservations(rev["ota_reservation_code"])
		self.assertEqual(len(res), 1)
		self.assertEqual(frappe.db.get_value("Guest", res[0].guest, "phone") or "", "")
		self.assertIn("Contact from", res[0].special_requests)
		self.assertIn("abc-123", res[0].special_requests)

	def test_cron_enqueues_one_pull_per_active_channex_connection(self):
		inactive = frappe.get_doc({"doctype": "Channel Manager Connection", "property": self.property,
			"provider": "Channex", "active": 0, "external_property_id": "prop-off"}).insert(ignore_permissions=True)
		aiosell = frappe.get_doc({"doctype": "Channel Manager Connection", "property": self.property,
			"provider": "AioSell", "active": 1, "external_property_id": "aio"}).insert(ignore_permissions=True)
		with patch("frappe.enqueue") as enqueue:
			cm.enqueue_channex_pulls()
		jobs = {c.kwargs.get("job_id"): c for c in enqueue.call_args_list}
		self.assertIn(f"channex-feed::{self.conn.name}", jobs)
		self.assertNotIn(f"channex-feed::{inactive.name}", jobs)
		self.assertNotIn(f"channex-feed::{aiosell.name}", jobs)
		call = jobs[f"channex-feed::{self.conn.name}"]
		self.assertEqual(call.args[0], "kamra.channel_manager.pull_feed")
		self.assertEqual(call.kwargs["queue"], "short")
		self.assertEqual(call.kwargs["connection"], self.conn.name)
		self.assertTrue(call.kwargs["deduplicate"])

	def test_revision_row_holds_no_guest_data(self):
		rev = self.rev()
		self.fake.serve(rev)
		self.pull()
		values = " ".join(str(v) for v in self.row(rev).as_dict().values())
		for secret in ("Ana", "Prueba", "765 432", rev["customer"]["mail"], "4111", "Quiet room"):
			self.assertNotIn(secret, values)


	# ── one property per connection, and a quiet Error Log ─────────────

	def feed_logs(self) -> int:
		return frappe.db.count("Error Log", {"method": f"Channex feed {self.conn.name}"})

	def revision_logs(self, rev) -> int:
		return frappe.db.count("Error Log", {"method": ("like", f"Channex revision {rev['id']}%")})

	def test_a_connection_without_a_channex_property_never_reads_the_feed(self):
		# without filter[property_id] the feed is the whole account's: acking
		# it would wipe another property's guests in Channex
		frappe.db.set_value("Channel Manager Connection", self.conn.name, "external_property_id", "")
		self.fake.serve(self.rev())
		before = self.feed_logs()
		self.assertEqual(self.pull(), {"acked": 0, "failed": 0, "skipped": 0})
		self.assertEqual(self.pull(), {"acked": 0, "failed": 0, "skipped": 0})
		self.assertEqual(self.fake.calls, [])
		self.assertEqual(self.feed_logs(), before + 1)
		log = frappe.get_all("Error Log", filters={"method": f"Channex feed {self.conn.name}"},
		                     fields=["error"], order_by="creation desc", limit=1)[0]
		self.assertIn("external_property_id", log.error)

	def test_a_revision_of_another_property_is_neither_applied_nor_acked(self):
		theirs = self.rev(property_id="prop-someone-else")
		mine = self.rev()
		self.fake.serve(theirs)
		self.fake.serve(mine)
		self.assertEqual(self.pull(), {"acked": 1, "failed": 0, "skipped": 1})
		self.assertEqual(self.fake.acks(), [mine["id"]])
		self.assertEqual(self.reservations(theirs["ota_reservation_code"]), [])
		self.assertFalse(frappe.db.exists("Channel Booking Revision", theirs["id"]))
		self.assertEqual(len(self.reservations(mine["ota_reservation_code"])), 1)
		# a revision that says no property is nobody's either
		anonymous = self.rev()
		anonymous.pop("property_id")
		self.fake.serve(anonymous)
		self.assertEqual(self.pull(), {"acked": 0, "failed": 0, "skipped": 2})
		self.assertNotIn(anonymous["id"], self.fake.acks())

	def test_a_revision_failing_every_pass_logs_once_an_hour(self):
		rev = self.rev()
		self.fake.serve(rev)
		with patch.object(cm, "_apply_event", side_effect=RuntimeError("boom")):
			for _ in range(3):
				self.assertEqual(self.pull()["failed"], 1)
		row = self.row(rev)
		self.assertEqual((row.status, row.attempts), ("Failed", 3))
		self.assertEqual(self.revision_logs(rev), 1)
		self.assertEqual(self.fake.acks(), [])
		# an hour later (the mark expired) the next failure logs again
		frappe.cache.delete_value(f"channex_revision_error::{self.conn.name}::{rev['id']}")
		with patch.object(cm, "_apply_event", side_effect=RuntimeError("boom")):
			self.pull()
		self.assertEqual((self.row(rev).attempts, self.revision_logs(rev)), (4, 2))

class ChannexWebhookTestCase(_ChannexConnectionMixin, IntegrationTestCase):
	"""The webhook is a signal: authenticate, enqueue the feed pull, answer."""

	def post(self, body, headers=None, connection=True, raw=None):
		"""post_webhook of test_channel_manager_bookings, with the headers and
		the raw body in the test's hands (the HMAC signs the raw body)."""
		from werkzeug.test import EnvironBuilder
		from frappe.app import make_form_dict
		data = raw if raw is not None else json.dumps(body).encode()
		request = EnvironBuilder(method="POST", path="/api/method/kamra.channel_manager.webhook",
			query_string={"connection": self.conn.name} if connection else None, data=data,
			content_type="application/json", headers=headers or {}).get_request()
		before = getattr(frappe.local, "request", None), frappe.local.form_dict
		frappe.local.request = request
		make_form_dict(request)
		frappe.set_user("Guest")  # nosemgrep: frappe-setuser -- test fixture: the endpoint's real caller
		try:
			return frappe.call("kamra.channel_manager.webhook", **frappe.form_dict)
		finally:
			frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- test fixture
			frappe.local.request, frappe.local.form_dict = before

	def signal(self, event="booking", property_id="prop-ut"):
		return {"event": event, "payload": {"booking_id": "b-1", "property_id": property_id,
			"revision_id": "r-1"}, "property_id": property_id, "user_id": None,
			"timestamp": "2026-11-16T00:00:00Z"}

	def test_booking_signal_only_enqueues_and_answers_at_once(self):
		with patch("frappe.enqueue") as enqueue, patch.object(cm, "_apply_event") as apply:
			start = time.monotonic()
			out = self.post(self.signal(), {"X-Webhook-Secret": "ut-secret"})
			elapsed = time.monotonic() - start
		self.assertEqual(out, {"ok": True, "queued": True})
		self.assertEqual(enqueue.call_count, 1)
		self.assertEqual(enqueue.call_args.args[0], "kamra.channel_manager.pull_feed")
		self.assertEqual(enqueue.call_args.kwargs["job_id"], f"channex-feed::{self.conn.name}")
		self.assertTrue(enqueue.call_args.kwargs["deduplicate"])
		self.assertEqual(enqueue.call_args.kwargs["queue"], "short")
		apply.assert_not_called()
		self.assertLess(elapsed, 1.0)

	def test_every_booking_event_enqueues(self):
		for event in ("booking_new", "booking_modification", "booking_cancellation", "non_acked_booking"):
			with patch("frappe.enqueue") as enqueue:
				out = self.post(self.signal(event), {"X-Webhook-Secret": "ut-secret"})
			self.assertEqual(out, {"ok": True, "queued": True}, event)
			self.assertEqual(enqueue.call_count, 1, event)

	def test_wrong_secret_is_refused_and_nothing_queued(self):
		with patch("frappe.enqueue") as enqueue:
			with self.assertRaises(frappe.PermissionError):
				self.post(self.signal(), {"X-Webhook-Secret": "wrong"})
		enqueue.assert_not_called()

	def test_missing_connection_is_a_validation_error(self):
		with self.assertRaises(frappe.ValidationError) as ctx:
			self.post(self.signal(), {"X-Webhook-Secret": "ut-secret"}, connection=False)
		self.assertNotIsInstance(ctx.exception, frappe.DoesNotExistError)
		self.assertIn("Missing connection", str(ctx.exception))

	def test_other_events_are_ignored(self):
		with patch("frappe.enqueue") as enqueue:
			out = self.post(self.signal("ari"), {"X-Webhook-Secret": "ut-secret"})
		self.assertEqual(out, {"ok": True, "ignored": "ari"})
		enqueue.assert_not_called()

	def test_another_property_is_ignored(self):
		with patch("frappe.enqueue") as enqueue:
			out = self.post(self.signal(property_id="someone-else"), {"X-Webhook-Secret": "ut-secret"})
		self.assertEqual(out, {"ok": True, "ignored": "other_property"})
		enqueue.assert_not_called()

	def test_unmapped_room_event_only_enqueues(self):  # (f6, HR-382)
		# no Error Log: a hotel room nobody mapped fails its revision (and the
		# health check says so); a host's own Airbnb listing must say nothing
		for event in ("booking_unmapped_room", "booking_unmapped_rate"):
			body = self.signal(event)
			body["payload"] = {"booking_revision_id": "r-1", "property_id": "prop-ut",
				"customer": {"name": "Ana", "mail": "ana-unmapped@example.test"}}
			before = frappe.db.count("Error Log")
			with patch("frappe.enqueue") as enqueue:
				out = self.post(body, {"X-Webhook-Secret": "ut-secret"})
			self.assertEqual(out, {"ok": True, "queued": True}, event)
			self.assertEqual(enqueue.call_count, 1, event)
			self.assertEqual(enqueue.call_args.args[0], "kamra.channel_manager.pull_feed", event)
			self.assertEqual(frappe.db.count("Error Log"), before, event)

	def signed(self, secret, raw, ts=None):
		ts = ts or str(int(time.time()))
		sig = hmac.new(secret.encode(), f"{ts}.".encode() + raw, hashlib.sha256).hexdigest()
		return {"x-hmac-timestamp": ts, "x-hmac-signature-256": sig, "x-hmac-keys-256": "k1"}

	def test_signing_secret_requires_a_valid_hmac(self):
		self.conn.webhook_signing_secret = "sign-secret"
		self.conn.save(ignore_permissions=True)
		raw = json.dumps(self.signal()).encode()
		with patch("frappe.enqueue") as enqueue:
			out = self.post(None, self.signed("sign-secret", raw), raw=raw)
		self.assertEqual(out, {"ok": True, "queued": True})
		self.assertEqual(enqueue.call_count, 1)
		for headers in (dict(self.signed("other-secret", raw), **{"X-Webhook-Secret": "ut-secret"}),
		                {"X-Webhook-Secret": "ut-secret"}):
			with patch("frappe.enqueue") as enqueue:
				with self.assertRaises(frappe.PermissionError):
					self.post(None, headers, raw=raw)
			enqueue.assert_not_called()

	def test_cron_entry_runs_every_minute(self):
		cron = frappe.get_hooks("scheduler_events")["cron"]
		self.assertIn("kamra.channel_manager.enqueue_channex_pulls", cron["* * * * *"])
