"""OTA guest messages through Channex (HR-371): the thread index, the bell,
the 403 of a property without Channex's messages app, the desk's reply and
the webhook signal. No HTTP here: FakeMessages stands in for channex._request.
Names and texts are invented."""

import copy
import json
import uuid
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import add_days, nowdate
from redis.exceptions import ConnectionError as RedisConnectionError

from kamra import channel_messages as cmsg
from kamra.channels import channex
from kamra.tests.test_channex_feed import _ChannexConnectionMixin
from kamra.tests.test_whatsapp_assistant import data_url, photo

SECRET = "Texto-del-huesped-que-no-se-guarda"

# HR-475: four invented Airbnb listings of the hotel, one per room type (code, name, price, listing id)
LISTED = (("DBL", "Doble", 90, "1000000000000000001"), ("DSU", "Doble Superior", 90, "1000000000000000002"),
          ("TPL", "Triple", 90, "1000000000000000003"), ("APT", "Apartamento", 160, "1000000000000000004"))


def listed_on_airbnb(case, fake, channel: str) -> dict[str, str]:
	"""The four room types of LISTED in case.property, each mapped by room
	(f"rt-{code}") and by its listing's rate plan (f"rp-{listing}"), and an
	Airbnb channel listing them: {code: room type name}."""
	types = {}
	for code, name, price, lid in LISTED:
		types[code] = frappe.get_doc({"doctype": "Room Type", "property": case.property,
			"room_type_code": code, "room_type_name": name, "base_price": price,
			"adults_capacity": 5 if code == "APT" else 2}).insert(ignore_permissions=True).name
		frappe.get_doc({"doctype": "Channel Room Mapping", "connection": case.conn.name,
			"room_type": types[code], "external_room_id": f"rt-{code}",
			"external_rate_id": f"rp-{lid}"}).insert(ignore_permissions=True)
	fake.channel(channel, [row[3] for row in LISTED])
	return types


def inquiry_event(tid: str, room_id: str) -> dict:
	"""A live_feed inquiry payload as Channex gives it: 31-12 to 05-01, 3 adults."""
	return {"message_thread_id": tid, "booking_details": {
		"checkin_date": "2026-12-31", "checkout_date": "2027-01-05", "currency": "USD",
		"guest_name": "Lucía Inventada", "listing_name": "Anuncio-que-no-se-guarda", "nights": 5,
		"number_of_adults": 3, "number_of_children": 0, "number_of_guests": 3, "number_of_infants": 0,
		"number_of_pets": 0, "payout_amount": "1234.56", "room_type_id": room_id}}


class FakeMessages:
	"""Channex's message_threads API in memory. Records every call as
	(method, path, params, payload)."""

	def __init__(self):
		self.threads: dict[str, dict] = {}
		self.calls: list[tuple] = []
		self.error: Exception | None = None
		self.channels: dict[str, dict] = {}  # GET channels/{id} (HR-409)
		self.channel_errors: list[Exception] = []  # raised, one per call, before answering
		self.msgs: dict[str, list] = {}  # GET message_threads/{id}/messages; without any, the list's last one
		self.live_feed: dict[str, dict] = {}  # GET live_feed/{id}: the event's payload (HR-475)
		self.live_feed_errors: list[Exception] = []  # raised, one per call, before answering

	def channel(self, cid, listings, *, kind="AirBNB", props=("prop-ut",)) -> None:
		"""A Channex channel mapping `listings` to `props`; plus one rate plan
		with no rate_plan_id (an unmapped listing), which never counts. Each
		listing's rate plan is f"rp-{listing}" (HR-475)."""
		self.channels[cid] = {"channel": kind, "properties": list(props), "rate_plans": [
			*({"rate_plan_id": f"rp-{lid}", "settings": {"listing_id": lid}} for lid in listings),
			{"rate_plan_id": None, "settings": {"listing_id": "casa-sin-mapear"}}]}

	def thread(self, tid, *, count=1, sender="guest", provider="BookingCom", booking=None,
	           prop="prop-ut", meta=None, channel=None, at=None, title=None) -> None:
		"""The thread with `count` messages, the last one `sender`'s at `at`
		(by default a minute per message: a new message, a later time).
		`title`: Channex's, the guest's name (69G); none by default."""
		at = at or f"2026-11-26T12:{min(count, 59):02d}:00.000000"
		self.threads[tid] = {"type": "message_thread", "id": tid, "attributes": {
			"title": title, "is_closed": False, "provider": provider,
			"message_count": count, "inserted_at": "2026-11-20T10:00:00.000000",
			"last_message_received_at": at,
			"last_message": {"message": SECRET, "attachments": [], "sender": sender,
			                 "inserted_at": at}, "meta": meta},
			"relationships": {"property": {"data": {"type": "property", "id": prop}},
			                  "booking": {"data": {"type": "booking", "id": booking} if booking else None},
			                  "channel": {"data": {"type": "channel", "id": channel} if channel else None}}}

	def talk(self, tid, *messages, **thread) -> None:
		"""The thread with these messages, each (sender, "HH:MM:SS[.ffffff]" of 26-11)."""
		rows = []
		for i, (sender, clock) in enumerate(messages):
			at = f"2026-11-26T{clock if '.' in clock else clock + '.000000'}"
			rows.append({"type": "message", "id": f"{tid}-m{i}", "attributes": {
				"message": SECRET, "sender": sender, "attachments": [], "inserted_at": at}})
		self.msgs[tid] = rows
		self.thread(tid, count=len(rows), sender=messages[-1][0], at=at, **thread)

	def reads(self, tid) -> int:
		return len([c for c in self.calls if c[0] == "GET" and c[1] == f"message_threads/{tid}/messages"])

	def __call__(self, conn, method, path, *, params=None, payload=None):
		self.calls.append((method, path, params, copy.deepcopy(payload)))
		if self.error:
			raise self.error
		if method == "GET" and path == "message_threads":
			data = list(self.threads.values())
			page = int(params.get("pagination[page]") or 1)
			limit = int(params.get("pagination[limit]") or 10)
			return {"meta": {"page": page, "limit": limit, "total": len(data)},
			        "data": copy.deepcopy(data[(page - 1) * limit:page * limit])}
		if method == "GET" and path.startswith("message_threads/") and path.endswith("/messages"):
			tid = path.split("/")[1]
			last = self.threads[tid]["attributes"]["last_message"]
			return {"meta": {}, "data": copy.deepcopy(self.msgs.get(tid) or [
				{"type": "message", "id": f"{tid}-last", "attributes": last}])}
		if method == "GET" and path.startswith("channels/"):
			if self.channel_errors:
				raise self.channel_errors.pop(0)
			cid = path.split("/", 1)[1]
			return {"data": {"type": "channel", "id": cid, "attributes": copy.deepcopy(self.channels[cid])}}
		if method == "GET" and path.startswith("live_feed/"):
			if self.live_feed_errors:
				raise self.live_feed_errors.pop(0)
			eid = path.split("/", 1)[1]
			if eid not in self.live_feed:
				raise channex.ChannexError(404, "not found")
			return {"data": {"type": "live_feed_event", "id": eid, "attributes": {
				"event": "inquiry", "payload": copy.deepcopy(self.live_feed[eid])}}}
		if method == "POST" and path == "attachments":
			return {"data": {"type": "attachment", "id": "file-new"}}
		if method == "POST" and path.endswith("/messages") and "attachment_id" in payload["message"]:
			return {"data": {"type": "message", "id": "msg-image", "attributes": {
				"message": None, "sender": "property", "attachments": [], "pending_attachments": ["file-new"],
				"inserted_at": "2026-11-26T13:00:00.000000"}}}
		if method == "POST" and path.endswith("/messages"):
			return {"data": {"type": "message", "id": "msg-new", "attributes": {
				"message": payload["message"]["message"], "sender": "property",
				"attachments": [], "inserted_at": "2026-11-26T13:00:00.000000"}}}
		raise AssertionError(f"FakeMessages: unexpected {method} {path}")


class ChannexMessagesTestCase(_ChannexConnectionMixin, IntegrationTestCase):
	def setUp(self):
		super().setUp()
		self.fake = FakeMessages()
		for key in (cmsg._OFF, cmsg._LIVE, cmsg._ERROR):
			frappe.cache.delete_value(key.format(connection=self.conn.name))
		# rows another test committed under a connection name that came back
		frappe.db.delete(cmsg.DT, {"connection": self.conn.name})
		self.tag = frappe.generate_hash(length=8)

	def th(self, n: str) -> str:
		"""A thread id of this test only."""
		return f"th-{n}-{self.tag}"

	def pull(self):
		with patch.object(frappe.db, "commit"), patch.object(channex, "_request", side_effect=self.fake):
			return cmsg.pull_messages(self.conn.name)

	def bells(self) -> list[dict]:
		return frappe.get_all("Kamra Notification", filters={
			"property": self.property, "reference_doctype": cmsg.DT},
			fields=["subject", "reference_name", "route"], order_by="creation asc")

	def booked(self, booking_id: str) -> str:
		guest = frappe.get_doc({"doctype": "Guest", "first_name": "Lucía",
			"last_name": "Inventada"}).insert(ignore_permissions=True).name
		res = frappe.get_doc({"doctype": "Reservation", "property": self.property,
			"room_type": self.room_type, "guest": guest, "status": "Confirmed",
			"check_in_date": add_days(nowdate(), 10), "check_out_date": add_days(nowdate(), 13),
			"adults": 2}).insert(ignore_permissions=True).name
		frappe.get_doc({"doctype": "Channel Booking Revision", "revision_id": "rev-" + booking_id,
			"connection": self.conn.name, "booking_id": booking_id, "status": "Acked",
			"results": json.dumps([{"result": "booked", "reservation": res}])}).insert(
			ignore_permissions=True)
		return res

	def test_sync_links_the_booking_and_rings_once_per_new_guest_message(self):
		res = self.booked(self.th("bk"))
		self.fake.thread(self.th("1"), count=2, booking=self.th("bk"))
		self.assertEqual(self.pull(), {"threads": 1, "rang": 0})  # first pass: quiet
		row = frappe.get_doc(cmsg.DT, self.th("1"))
		self.assertEqual((row.reservation, row.property, row.notified_count, row.last_sender),
		                 (res, self.property, 2, "guest"))
		self.assertEqual(self.bells(), [])

		self.fake.thread(self.th("1"), count=3, booking=self.th("bk"))  # the guest writes again
		self.assertEqual(self.pull()["rang"], 1)
		self.assertEqual(self.pull()["rang"], 0)  # nothing new: no second ring
		guest = frappe.db.get_value("Reservation", res, "guest_name")
		self.assertEqual([(b.subject, b.reference_name, b.route) for b in self.bells()],
		                 [(f"New message from Booking.com: {guest}", self.th("1"), f"/ota-messages?thread={self.th('1')}")])

		self.fake.thread(self.th("1"), count=4, sender="property", booking=self.th("bk"))  # the hotel answered
		self.fake.thread(self.th("2"), count=1, provider="Expedia")  # a new thread, no booking yet
		self.assertEqual(self.pull()["rang"], 1)
		self.assertEqual([b.subject for b in self.bells()][1:],
		                 ["New message from Expedia: Guest from Expedia"])
		self.assertEqual(frappe.db.get_value(cmsg.DT, self.th("1"), "notified_count"), 4)

		# the desks ask for the list at once: while another asks Channex, this one waits its turn, and the list comes anyway,
		# also when the turn does not come or the cache is down
		live = cmsg._LIVE.format(connection=self.conn.name)
		name = frappe.cache.make_key(live + ":turn")

		def listed() -> tuple[int, int]:
			frappe.cache.delete_value(live)
			before = len(self.fake.calls)
			with patch.object(channex, "_request", side_effect=self.fake):
				return len(cmsg.threads(property=self.property)["threads"]), len(self.fake.calls) - before
		other = frappe.cache.lock(name, timeout=30)
		self.assertTrue(other.acquire(blocking=False))
		self.assertTrue(frappe.cache.exists(live + ":turn"))
		with patch.object(cmsg, "_LIVE_WAIT", 0.1):
			self.assertEqual(listed(), (2, 0))
		other.release()
		self.assertEqual(listed(), (2, 1))
		self.assertFalse(frappe.cache.exists(live + ":turn"))  # and leaves it to the next one
		with patch.object(frappe.cache, "lock", side_effect=RedisConnectionError("UT down")):
			self.assertEqual(listed(), (2, 1))

		# a thread that cannot be indexed is logged with ids only
		self.fake.thread(self.th("3"), count=1)
		with patch.object(cmsg, "_reservation_for", side_effect=ValueError(SECRET)):
			self.fake.thread(self.th("3"), count=1, booking="bk-x")
			self.pull()
		logs = frappe.get_all("Error Log", filters={"method": f"Channex messages {self.conn.name}"},
		                      fields=["error"], order_by="creation desc", limit=1)
		self.assertTrue(logs)
		self.assertIn(self.th("3"), logs[0].error)
		for row in frappe.get_all(cmsg.DT, filters={"property": self.property}, fields=["*"]):
			self.assertNotIn(SECRET, json.dumps(row, default=str))
		self.assertNotIn(SECRET, logs[0].error)

	def test_a_higher_count_with_the_same_guest_message_is_no_new_message(self):  # HR-428
		"""Booking.com's "no reply needed" (the assistant marks it) raises
		Channex's message_count with no new message: no bell, no turn for the
		assistant, the mark stays. A later guest message rings once; a thread
		indexed before HR-428 does not ring for its old message."""
		told = []
		later = "2026-12-04T16:38:42.123456"
		self.fake.thread(self.th("bdc"), count=1)
		self.pull()  # the quiet first pass

		def bump(tid, count, received):
			"""Channex after a mark: the count and the list's times move, the last message does not."""
			self.fake.threads[tid]["attributes"].update(message_count=count, last_message_received_at=received)

		with patch("kamra.assistant_conversations.ota_guest_message",
		           side_effect=lambda *a, **k: told.append(a[4]) or True):
			self.fake.thread(self.th("p"), count=5, at=later)  # her "thanks"
			self.assertEqual(self.pull()["rang"], 1)
			frappe.db.set_value(cmsg.DT, self.th("p"), "no_reply_needed", 1)  # the assistant marked it
			for n, received in ((6, "2026-12-04T21:32:10.000000"), (7, "2026-12-04T21:36:12.000000")):
				bump(self.th("p"), n, received)
				self.assertEqual(self.pull()["rang"], 0)
			row = frappe.db.get_value(cmsg.DT, self.th("p"), ["message_count", "no_reply_needed",
			                                                  "notified_guest_at"], as_dict=True)
			self.assertEqual((row.message_count, row.no_reply_needed, str(row.notified_guest_at)),
			                 (7, 1, "2026-12-04 16:38:42.123456"))
			self.assertEqual((len(self.bells()), told), (1, [5]))

			self.fake.thread(self.th("p"), count=8, at="2026-12-05T09:00:00.000000")  # she writes again
			self.assertEqual(self.pull()["rang"], 1)
			self.assertEqual(self.pull()["rang"], 0)
			self.assertEqual((len(self.bells()), told), (2, [5, 8]))
			self.assertEqual(frappe.db.get_value(cmsg.DT, self.th("p"), "no_reply_needed"), 0)

			# a thread indexed before HR-428 (no notified_guest_at): its old message stays quiet
			self.fake.thread(self.th("old"), count=3, at=later)
			bump(self.th("old"), 4, "2026-12-05T02:56:37.000000")
			self.assertEqual(self.pull()["rang"], 1)
			frappe.db.set_value(cmsg.DT, self.th("old"), "notified_guest_at", None)
			bump(self.th("old"), 9, "2026-12-05T03:00:00.000000")
			self.assertEqual(self.pull()["rang"], 0)
			self.assertEqual(str(frappe.db.get_value(cmsg.DT, self.th("old"), "notified_guest_at")),
			                 "2026-12-04 16:38:42.123456")
			self.fake.thread(self.th("old"), count=10, at="2026-12-05T09:30:00.000000")  # its first new one
			self.assertEqual(self.pull()["rang"], 1)
			self.assertEqual((len(self.bells()), told), (4, [5, 8, 4, 10]))

	def unanswered(self, tid) -> bool:
		return cmsg._unanswered(frappe.db.get_value(cmsg.DT, tid, cmsg._FIELDS, as_dict=True))

	def test_a_guest_message_is_not_answered_by_an_automatic_one_nor_by_a_reply_that_crossed_it(self):  # HR-453
		self.fake.thread(self.th("0"))
		self.pull()  # the quiet first pass
		tid = self.th("auto")
		# the guest books and asks; the platform posts its own message in the hotel's name 0.4 s later
		self.fake.talk(tid, ("guest", "19:04:22.187"), ("property", "19:04:22.629"))
		self.assertEqual(self.pull()["rang"], 1)
		self.assertTrue(self.unanswered(tid))
		self.assertEqual(self.pull()["rang"], 0)
		self.assertEqual(self.fake.reads(tid), 1)  # read once, not on every pass
		# a person answers from the extranet: answered
		self.fake.talk(tid, ("guest", "19:04:22.187"), ("property", "19:04:22.629"), ("property", "19:20:00"))
		self.assertEqual(self.pull()["rang"], 0)
		self.assertFalse(self.unanswered(tid))
		# the platform's "system" message behind the guest's hides nothing either
		self.fake.talk(tid, ("guest", "19:04:22.187"), ("property", "19:04:22.629"), ("property", "19:20:00"),
		               ("guest", "20:00:00"), ("system", "20:05:00"))
		self.assertEqual(self.pull()["rang"], 1)
		self.assertTrue(self.unanswered(tid))

		# the desk answers what it has on screen while the guest, not synced yet, writes again
		tid = self.th("cruce")
		self.fake.talk(tid, ("guest", "12:00:00"))
		self.assertEqual(self.pull()["rang"], 1)
		with patch.object(channex, "_request", side_effect=self.fake):
			cmsg.thread(property=self.property, thread=tid)
			cmsg.reply(property=self.property, thread=tid, text="Desde las 14:00.")  # the fake sends it at 13:00
		self.assertFalse(self.unanswered(tid))
		self.fake.talk(tid, ("guest", "12:00:00"), ("guest", "12:59:30"), ("property", "13:00:00"))
		self.assertEqual(self.pull()["rang"], 1)
		self.assertTrue(self.unanswered(tid))

		# Channex fails while the thread is read: the next pass takes it again
		tid = self.th("falla")
		self.fake.talk(tid, ("guest", "12:00:00"), ("property", "12:00:01"))
		with patch.object(cmsg, "read_thread", side_effect=channex.ChannexError(500, "down")):
			self.assertEqual(self.pull()["rang"], 0)
		self.assertEqual(self.pull()["rang"], 1)

	def test_threads_from_before_the_mark_come_back_unanswered_without_a_bell(self):  # HR-453
		over = self.booked(self.th("bk-fin"))
		frappe.db.set_value("Reservation", over, "status", "Cancelled")
		self.booked(self.th("bk-viva"))
		for n in ("viva", "fin"):
			self.fake.talk(self.th(n), ("guest", "19:04:22.1"), ("property", "19:04:22.6"), booking=self.th(f"bk-{n}"))
		self.fake.talk(self.th("contestada"), ("guest", "19:00:00"), ("property", "19:30:00"))
		self.pull()  # indexed with the hotel's message last and no answered_guest_at, as before HR-453
		self.assertFalse(self.unanswered(self.th("viva")))
		self.assertEqual(self.pull()["rang"], 0)
		self.assertEqual([self.unanswered(self.th(n)) for n in ("viva", "fin", "contestada")], [True, False, False])
		self.pull()
		self.assertEqual((self.fake.reads(self.th("viva")), self.bells()), (1, []))

	def test_without_the_messages_app_the_pull_pauses_and_the_desk_sees_app_missing(self):
		self.fake.thread(self.th("1"))
		self.fake.error = channex.ChannexError(403, "forbidden")
		self.assertEqual(self.pull(), {"skipped": "messaging_off"})
		calls = len(self.fake.calls)
		self.assertEqual(self.pull(), {"skipped": "messaging_off"})
		self.assertEqual(len(self.fake.calls), calls)  # paused: Channex is not asked again
		self.assertFalse(frappe.db.exists(cmsg.DT, {"connection": self.conn.name}))
		frappe.cache.delete_value(cmsg._OFF.format(connection=self.conn.name))
		with patch.object(channex, "_request", side_effect=self.fake):
			out = cmsg.threads(property=self.property)
		self.assertTrue(out["app_missing"])
		self.assertEqual(out["threads"], [])

	def test_reply_posts_to_its_thread_and_refuses_empty_text_or_another_hotels_thread(self):
		self.fake.thread(self.th("1"), count=2)
		self.pull()
		with patch.object(channex, "_request", side_effect=self.fake):
			out = cmsg.reply(property=self.property, thread=self.th("1"), text="  Sí, el desayuno está incluido. ")
		posts = [c for c in self.fake.calls if c[0] == "POST"]
		self.assertEqual(posts, [("POST", f"message_threads/{self.th('1')}/messages", None,
		                          {"message": {"message": "Sí, el desayuno está incluido."}})])
		self.assertEqual((out["sender"], out["text"]), ("property", "Sí, el desayuno está incluido."))
		row = frappe.get_doc(cmsg.DT, self.th("1"))
		self.assertEqual((row.last_sender, row.message_count, row.notified_count), ("property", 3, 3))

		other = frappe.get_doc({"doctype": "Property", "property_name": "TEST CHX OTRO " + frappe.generate_hash(length=6),
			"country": "Uruguay", "currency": "USD"}).insert(ignore_permissions=True).name
		other_conn = frappe.get_doc({"doctype": "Channel Manager Connection", "property": other,
			"provider": "Channex", "active": 1, "external_property_id": "prop-otro",
			"webhook_secret": "ut-secret"}).insert(ignore_permissions=True).name
		frappe.get_doc({"doctype": cmsg.DT, "thread_id": self.th("otro"), "connection": other_conn,
			"property": other, "provider": "BookingCom", "message_count": 1,
			"last_sender": "guest"}).insert(ignore_permissions=True)
		with patch.object(channex, "_request", side_effect=self.fake):
			with self.assertRaises(frappe.ValidationError):
				cmsg.reply(property=self.property, thread=self.th("1"), text="   ")
			with self.assertRaises(frappe.DoesNotExistError):
				cmsg.reply(property=self.property, thread=self.th("otro"), text="Hola")
		self.assertEqual(len([c for c in self.fake.calls if c[0] == "POST"]), 1)

	def test_an_image_goes_out_once_and_what_may_have_gone_out_is_not_sent_again(self):  # 98A
		data, tid = data_url(photo()), self.th("1")
		self.fake.thread(tid, count=2)
		self.pull()
		stops = []  # what the message gets instead of an answer, in order

		def request(conn, method, path, **more):
			out = self.fake(conn, method, path, **more)
			if method == "POST" and path.endswith("/messages") and stops:
				raise stops.pop(0)
			return out

		def send(client_id):
			return cmsg.reply_image(property=self.property, thread=tid, data=data, client_id=client_id)

		def messages() -> list:
			return [c[3] for c in self.fake.calls if c[0] == "POST" and c[1] == f"message_threads/{tid}/messages"]

		with patch.object(channex, "_request", side_effect=request):
			number = str(uuid.uuid4())
			self.assertEqual([send(number), send(number)], [{"sent": True, "id": "msg-image"}] * 2)
			self.assertEqual(messages(), [{"message": {"attachment_id": "file-new"}}])  # with a text, it goes without the image
			row = frappe.get_doc(cmsg.DT, tid)
			self.assertEqual((row.last_sender, row.message_count, row.notified_count), ("property", 3, 3))
			for cut in (channex.ChannexError(0, "timeout"), channex.ChannexError(503, "down")):
				number, before = str(uuid.uuid4()), len(messages())
				stops.append(cut)
				self.assertEqual([send(number), send(number)], [{"sent": False, "unsure": True}] * 2)
				self.assertEqual(len(messages()), before + 1)
			number = str(uuid.uuid4())
			stops.append(channex.ChannexError(422, "image too small"))
			with self.assertRaises(frappe.ValidationError) as refused:
				send(number)
			self.assertIn("Booking.com did not accept the message: image too small", str(refused.exception))
			self.assertTrue(send(number)["sent"])

	def test_an_image_channex_took_without_naming_it_is_not_sent_again(self):  # 98A
		tid, number = self.th("1"), str(uuid.uuid4())
		self.fake.thread(tid, count=2)
		self.pull()

		def request(conn, method, path, **more):
			out = self.fake(conn, method, path, **more)
			return {} if method == "POST" and path.endswith("/messages") else out  # a 200 that says nothing

		with patch.object(channex, "_request", side_effect=request):
			for _again in range(2):
				self.assertEqual(cmsg.reply_image(property=self.property, thread=tid, data=data_url(photo()),
				                                  client_id=number), {"sent": False, "unsure": True})
		self.assertEqual(len([c for c in self.fake.calls if c[0] == "POST" and c[1].endswith("/messages")]), 1)

	def test_the_conversation_shows_images_refusals_and_what_is_on_its_way(self):  # 98A
		tid = self.th("1")
		self.fake.talk(tid, ("guest", "12:00:00"), ("property", "12:01:00"), ("property", "12:02:00"),
		               ("property", "12:03:00"))
		guest, sent, refused, coming = (m["attributes"] for m in self.fake.msgs[tid])
		guest.update(attachments=["attachments/a1/foto", "attachments/a2/ticket.pdf"], message="")
		sent.update(status="sent")
		refused.update(error_code="image_too_small")
		coming.update(pending_attachments=["file-new"], status="queued", message="")
		self.fake.threads[tid]["attributes"]["last_message"].update(message="", attachments=["attachments/a1/foto"])
		self.pull()
		files = {"attachments/a1/foto": (photo(), "text/html"), "attachments/a2/ticket.pdf": (b"%PDF-ut", "image/jpeg")}
		asked = []

		def fetch(conn, where):
			asked.append(where)
			if where not in files:
				raise channex.ChannexError(404, "gone")
			return files[where]

		with patch.object(channex, "_request", side_effect=self.fake), \
				patch.object(channex, "fetch_attachment", side_effect=fetch):
			frappe.cache.delete_value(cmsg._LIVE.format(connection=self.conn.name))
			self.assertEqual(cmsg.threads(property=self.property)["threads"][0]["preview"], "Image")
			out = cmsg.thread(property=self.property, thread=tid)["messages"]
			self.assertEqual(out[0]["attachments"], [{"index": 0, "image": True}, {"index": 1, "image": False}])
			self.assertEqual([(m["pending"], m["failed"]) for m in out], [(False, None), (False, None),
				(False, "Booking.com did not accept the message: image_too_small"), (True, None)])
			reads, served = self.fake.reads(tid), []
			for index in (0, 1):
				cmsg.attachment(property=self.property, thread=tid, message=f"{tid}-m0", index=index)
				served.append((frappe.local.response["content_type"], frappe.local.response["display_content_as"]))
			self.assertEqual(served, [("image/jpeg", "inline"), ("application/octet-stream", "attachment")])
			self.assertEqual(self.fake.reads(tid), reads)  # no second reading of the conversation for its photos
			files["attachments/b1/foto"] = files.pop("attachments/a1/foto")  # the address no longer opens
			guest["attachments"][0] = "attachments/b1/foto"
			cmsg.attachment(property=self.property, thread=tid, message=f"{tid}-m0", index=0)
			self.assertEqual((asked[-2:], self.fake.reads(tid)), (["attachments/a1/foto", "attachments/b1/foto"], reads + 1))
		for key in ("type", "filename", "filecontent", "content_type", "display_content_as"):
			frappe.local.response.pop(key, None)

	def test_no_reply_needed_outside_booking_is_kamras_mark_only(self):  # HR-436
		"""An Expedia or Airbnb "thanks" leaves the unanswered ones with nothing
		sent to Channex. (The guest writing again clears it on any platform: the
		HR-428 test above.)"""
		self.fake.thread(self.th("exp"), count=2, provider="Expedia")
		self.pull()

		def unanswered() -> bool:
			with patch.object(channex, "_request", side_effect=self.fake):
				rows = cmsg.threads(property=self.property)["threads"]
			return next(r["unanswered"] for r in rows if r["thread"] == self.th("exp"))

		self.assertTrue(unanswered())
		calls = len(self.fake.calls)
		with patch.object(channex, "_request", side_effect=self.fake):
			self.assertEqual(cmsg.no_reply_needed(property=self.property, thread=self.th("exp")), {"ok": True})
		self.assertEqual(len(self.fake.calls), calls)
		self.assertFalse(unanswered())
		self.pull()  # the next sync, with the same last message, keeps the mark
		self.assertFalse(unanswered())

	def test_the_menus_number_is_the_one_of_the_lists_this_user_may_answer(self):  # 102A
		from kamra import message_center, whatsapp
		from kamra.realtime import MESSAGES_EVENT
		from kamra.tests.audit_fixtures import ensure_user

		guest = "59899" + str(int(self.tag, 16))[:6]
		def wrote(number: str, property: str | None = None) -> None:
			whatsapp._log(property or self.property, None, "Inbound", "59829000388", number, "Text", "Hola")

		def listed() -> int:
			with patch.object(channex, "_request", side_effect=self.fake):
				rows = cmsg.threads(property=self.property)["threads"] + whatsapp.threads(self.property)
			return sum(r["unanswered"] for r in rows)

		def said(expected: int, told: bool | None = None) -> None:
			calls = len(self.fake.calls)
			with patch.object(channex, "_request", side_effect=self.fake):
				self.assertEqual(message_center.unanswered(self.property), {"count": expected})
			self.assertEqual(len(self.fake.calls), calls)  # nothing asked to Channex
			self.assertEqual(listed(), expected)
			if told is not None:
				self.assertEqual([c for c in pub.call_args_list if c.args[0] == MESSAGES_EVENT] != [], told)
			pub.reset_mock()

		with patch.object(frappe, "publish_realtime") as pub:
			self.fake.thread(self.th("exp"), count=2, provider="Expedia")
			self.fake.thread(self.th("bkg"), count=2)
			self.fake.thread(self.th("done"), count=2, sender="property")
			self.pull()
			for number in (guest, "+" + guest, guest, "UY.1349"):  # one guest, three messages; and another
				wrote(number)
			whatsapp._log(self.property, None, "Outbound", "59899000000", "59829000388", "Text", "Buenas")
			said(4, told=True)
			self.pull()  # nothing new
			said(4, told=False)

			with patch.object(channex, "_request", side_effect=self.fake):
				cmsg.reply(property=self.property, thread=self.th("bkg"), text="Sí")
			said(3, told=True)
			with patch.object(channex, "_request", side_effect=self.fake):
				cmsg.no_reply_needed(property=self.property, thread=self.th("exp"))
			said(2, told=True)
			whatsapp.no_reply_needed(self.property, "UY.1349")
			said(1, told=True)
			self.fake.thread(self.th("exp"), count=3, provider="Expedia")  # the guest writes again
			self.pull()
			said(2, told=True)

			other = frappe.get_doc({"doctype": "Property", "property_name": "TEST CHX B " + self.tag}).insert(
				ignore_permissions=True).name
			wrote(guest, other)
			self.assertEqual(message_center.unanswered(other), {"count": 1})
			said(2)

			may, only = frappe.has_permission, "WhatsApp Message"
			with patch.object(frappe, "has_permission", lambda dt, *a, **k: dt == only and may(dt, *a, **k)):
				self.assertEqual(message_center.unanswered(self.property), {"count": 1})

			# without Channex's messages app its list is empty, and so is its part of the number
			frappe.cache.set_value(cmsg._OFF.format(connection=self.conn.name), "messaging_off")
			self.assertEqual(message_center.unanswered(self.property), {"count": 1})
			frappe.cache.delete_value(cmsg._OFF.format(connection=self.conn.name))

		def broken(event, *args, **kwargs):
			if event == MESSAGES_EVENT:
				raise RuntimeError

		with patch.object(frappe, "publish_realtime", broken):
			wrote("59899123123")  # a failed notice never stops the message
		self.assertEqual(message_center.unanswered(self.property), {"count": 3})

		desk = ensure_user("ut.mc.desk@example.com", ["Front Desk"])
		frappe.get_doc({"doctype": "User Permission", "user": desk, "allow": "Property", "for_value": other}).insert(
			ignore_permissions=True)
		for user in (desk, ensure_user("ut.mc.hk@example.com", ["Housekeeping"])):
			frappe.set_user(user)  # nosemgrep: frappe-setuser -- another property's desk, and who answers nobody
			self.assertRaises(frappe.PermissionError, message_center.unanswered, self.property)
		frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- back to the fixture's

	# ── HR-382: an Airbnb thread enters the index only as a hotel stay ──

	def ch(self) -> str:
		"""A Channex channel id of this test only (its listings cache too)."""
		return f"ch-{self.tag}"

	def no_error_log_names(self, tid: str) -> None:
		self.assertFalse(frappe.get_all("Error Log", filters={"error": ("like", f"%{tid}%")}, limit=1), tid)

	def test_an_airbnb_thread_not_positively_a_hotel_stay_leaves_no_trace(self):  # (m1)
		self.fake.thread(self.th("bdc"), count=1)  # a Booking thread: the next pass is not the quiet one
		self.pull()
		# HR-409: an inquiry on a host's own listing of the same account, and one without meta
		self.fake.channel(self.ch(), ["hotel-1"])
		self.fake.thread(self.th("casa-consulta"), count=1, provider="AirBNB",
		                 meta={"listing_id": "casa-1", "reservation_live_feed_event_id": "lf-1"},
		                 channel=self.ch())
		# a Channex booking whose revision never applied (a host's own listing)
		frappe.get_doc({"doctype": "Channel Booking Revision", "revision_id": "rev-" + self.th("bk-casa"),
			"connection": self.conn.name, "booking_id": self.th("bk-casa"), "status": "Failed"}).insert(
			ignore_permissions=True)
		self.fake.thread(self.th("casa"), count=2, provider="AirBNB", booking=self.th("bk-casa"))
		self.fake.thread(self.th("consulta"), count=1, provider="AirBNB")  # an inquiry: no booking
		calls = len(self.fake.calls)
		self.assertEqual(self.pull()["rang"], 0)
		for n in ("casa", "consulta", "casa-consulta"):
			self.assertFalse(frappe.db.exists(cmsg.DT, self.th(n)), n)
			self.no_error_log_names(self.th(n))
		self.assertEqual(self.bells(), [])
		allowed = {("GET", "message_threads"), ("GET", f"channels/{self.ch()}")}
		self.assertLessEqual({(c[0], c[1]) for c in self.fake.calls[calls:]}, allowed)
		# the listings cache holds only the hotel's mapped listings
		self.assertEqual(frappe.cache.get_value(cmsg._LISTINGS.format(
			connection=self.conn.name, channel=self.ch())), {"hotel-1": "rp-hotel-1"})  # HR-475: with its plan
		# the desk lists and caches only the hotel's thread
		with patch.object(channex, "_request", side_effect=self.fake):
			out = cmsg.threads(property=self.property)
		self.assertEqual([t["thread"] for t in out["threads"]], [self.th("bdc")])
		cached = frappe.cache.get_value(cmsg._LIVE.format(connection=self.conn.name))
		self.assertEqual(set(cached["previews"]), {self.th("bdc")})
		self.assertLessEqual({(c[0], c[1]) for c in self.fake.calls[calls:]}, allowed)

	def test_an_airbnb_thread_of_an_applied_booking_is_indexed_and_rings_once(self):  # (m2)
		self.fake.thread(self.th("bdc"), count=1)
		self.pull()
		res = self.booked(self.th("bk"))
		self.fake.thread(self.th("abb"), count=1, provider="AirBNB", booking=self.th("bk"))
		self.assertEqual(self.pull()["rang"], 1)
		self.assertEqual(self.pull()["rang"], 0)
		row = frappe.get_doc(cmsg.DT, self.th("abb"))
		self.assertEqual((row.reservation, row.provider, row.property), (res, "AirBNB", self.property))
		guest = frappe.db.get_value("Reservation", res, "guest_name")
		self.assertEqual([b.subject for b in self.bells()], [f"New message from Airbnb: {guest}"])

	# ── HR-409: an inquiry on one of the hotel's listings enters; a host's never ──

	def test_an_inquiry_on_a_hotel_listing_is_indexed_then_linked_to_its_booking(self):  # (m3)
		self.fake.thread(self.th("bdc"), count=1)
		self.pull()
		self.fake.channel(self.ch(), ["hotel-1", "hotel-2"])
		meta = {"listing_id": "hotel-1", "reservation_live_feed_event_id": "lf-1"}
		self.fake.thread(self.th("inq"), count=1, provider="AirBNB", meta=meta, channel=self.ch())
		self.assertEqual(self.pull()["rang"], 1)
		row = frappe.get_doc(cmsg.DT, self.th("inq"))
		self.assertEqual((row.reservation, row.provider, row.property), (None, "AirBNB", self.property))
		# HR-412: the bell says it is an inquiry; with no name in the title, the inbox says "Via Airbnb" (below)
		self.assertEqual([b.subject for b in self.bells()], ["New message from Airbnb: Inquiry, not booked yet"])
		with patch.object(channex, "_request", side_effect=self.fake):
			out = {t["thread"]: t for t in cmsg.threads(property=self.property)["threads"]}
		self.assertEqual((out[self.th("inq")]["inquiry"], out[self.th("inq")]["guest_name"]),
		                 (True, "Via Airbnb"))
		self.assertFalse(out[self.th("bdc")]["inquiry"])

		# the guest books: the same thread, now with its booking and no meta
		res = self.booked(self.th("bk"))
		self.fake.thread(self.th("inq"), count=1, provider="AirBNB", booking=self.th("bk"),
		                 channel=self.ch())
		self.assertEqual(self.pull()["rang"], 0)
		self.assertEqual(self.pull()["rang"], 0)
		self.assertEqual(frappe.db.get_value(cmsg.DT, self.th("inq"), "reservation"), res)
		self.assertEqual(frappe.get_all(cmsg.DT, filters={"property": self.property, "provider": "AirBNB"},
		                                pluck="name"), [self.th("inq")])
		frappe.cache.delete_value(cmsg._LIVE.format(connection=self.conn.name))
		with patch.object(channex, "_request", side_effect=self.fake):
			out = {t["thread"]: t for t in cmsg.threads(property=self.property)["threads"]}
		guest = frappe.db.get_value("Reservation", res, "guest_name")
		self.assertEqual((out[self.th("inq")]["inquiry"], out[self.th("inq")]["guest_name"],
		                  out[self.th("inq")]["reservation"]), (False, guest, res))
		self.assertEqual(len(self.bells()), 1)

	def test_a_thread_says_the_name_the_platform_gives_until_it_has_a_booking(self):  # 69G
		def names() -> dict:
			frappe.cache.delete_value(cmsg._LIVE.format(connection=self.conn.name))
			with patch.object(channex, "_request", side_effect=self.fake):
				return {t["thread"]: t["guest_name"] for t in cmsg.threads(property=self.property)["threads"]}

		def inquiry(n: str, title, **kw) -> None:
			self.fake.thread(self.th(n), provider="AirBNB", channel=self.ch(), title=title,
			                 meta=None if kw else {"listing_id": "hotel-1"}, **kw)

		self.fake.thread(self.th("bdc"))
		self.pull()  # the quiet first pass
		self.fake.channel(self.ch(), ["hotel-1"])
		inquiry("larga", "inquiry From  Ana María ")  # the two forms Airbnb's come in
		inquiry("sola", "Bruno")
		inquiry("vacia", "Inquiry from")
		self.fake.thread(self.th("exp"), provider="Expedia", title="Carla Inventada")
		self.assertEqual(self.pull()["rang"], 4)
		self.assertEqual({b.reference_name: b.subject for b in self.bells()}, {
			self.th("larga"): "New message from Airbnb: Ana María · Inquiry, not booked yet",
			self.th("sola"): "New message from Airbnb: Bruno · Inquiry, not booked yet",
			self.th("vacia"): "New message from Airbnb: Inquiry, not booked yet",
			self.th("exp"): "New message from Expedia: Carla Inventada"})
		# the bell of a guest who waits for the assistant says the same
		self.assertEqual(cmsg.bell_guest_of(self.th("larga"), None, "AirBNB"), "Ana María · Inquiry, not booked yet")
		known = {self.th("bdc"): "Guest from Booking.com", self.th("larga"): "Ana María", self.th("sola"): "Bruno",
		         self.th("vacia"): "Via Airbnb", self.th("exp"): "Carla Inventada"}
		self.assertEqual(names(), known)

		# indexed before the field: the next pass names it, with no bell; an empty title clears nothing
		frappe.db.set_value(cmsg.DT, self.th("larga"), "guest_name", None)
		self.assertEqual(names()[self.th("larga")], "Via Airbnb")
		inquiry("sola", "")
		self.assertEqual(self.pull()["rang"], 0)
		self.assertEqual(names(), known)

		# with a booking, the booking's guest
		res = self.booked(self.th("bk"))
		inquiry("larga", "Ana María", booking=self.th("bk"))
		self.assertEqual(self.pull()["rang"], 0)
		self.assertEqual(names()[self.th("larga")], frappe.db.get_value("Reservation", res, "guest_name"))

	def test_an_inquiry_waits_while_channex_cannot_name_the_hotel_listings(self):  # (m4)
		self.fake.thread(self.th("bdc"), count=1)
		self.pull()
		self.fake.channel(self.ch(), ["hotel-1"])
		self.fake.thread(self.th("inq"), count=1, provider="AirBNB",
		                 meta={"listing_id": "hotel-1"}, channel=self.ch())
		self.fake.channel_errors = [channex.ChannexError(500, "boom"),
		                            channex.ChannexRateLimited(429, "slow down", 60)]
		for _attempt in range(2):
			out = self.pull()
			self.assertNotIn("paused", out)
			self.assertFalse(frappe.db.exists(cmsg.DT, self.th("inq")))
			self.assertIsNone(frappe.cache.get_value(cmsg._OFF.format(connection=self.conn.name)))
			self.assertIsNone(frappe.cache.get_value(cmsg._LISTINGS.format(
				connection=self.conn.name, channel=self.ch())))
		self.assertEqual(self.fake.channel_errors, [])  # both failures were met
		self.no_error_log_names(self.th("inq"))
		self.assertEqual(self.bells(), [])

		# not an Airbnb channel, or not linked to this property: still out
		for n, kind, props in (("otro", "BookingCom", ("prop-ut",)), ("ajeno", "AirBNB", ("prop-otra",))):
			cid = f"ch-{n}-{self.tag}"
			self.fake.channel(cid, ["hotel-1"], kind=kind, props=props)
			self.fake.thread(self.th(n), count=1, provider="AirBNB", meta={"listing_id": "hotel-1"}, channel=cid)
		self.assertEqual(self.pull()["rang"], 1)  # Channex answers again: only the hotel's inquiry
		self.assertTrue(frappe.db.exists(cmsg.DT, self.th("inq")))
		for n in ("otro", "ajeno"):
			self.assertFalse(frappe.db.exists(cmsg.DT, self.th(n)), n)
			self.no_error_log_names(self.th(n))

	# ── HR-475: an inquiry keeps its listing's room type and what the guest picked ──

	def inquiry(self, tid: str) -> dict | None:
		return cmsg.inquiry_of(frappe.db.get_value(cmsg.DT, tid, "airbnb_inquiry"))

	def live_feed_calls(self, since: int = 0) -> list:
		return [c for c in self.fake.calls[since:] if c[1].startswith("live_feed/")]

	def test_an_inquiry_keeps_its_listing_room_type_and_what_the_guest_picked(self):  # (m5)
		self.fake.thread(self.th("bdc"), count=1)
		self.pull()
		types = listed_on_airbnb(self, self.fake, self.ch())
		apt = LISTED[3][3]
		meta = {"listing_id": apt, "reservation_live_feed_event_id": "lf-apt"}
		self.fake.live_feed["lf-apt"] = inquiry_event(self.th("inq"), "rt-APT")
		self.fake.thread(self.th("inq"), count=1, provider="AirBNB", meta=meta, channel=self.ch())
		self.pull()
		expected = {"adults": 3, "channel": self.ch(), "check_in": "2026-12-31", "check_out": "2027-01-05",
		            "children": 0, "infants": 0, "listing_id": apt, "read": True, "room_type": types["APT"]}
		self.assertEqual(self.inquiry(self.th("inq")), expected)  # nothing else of the inquiry
		self.assertEqual(len(self.live_feed_calls()), 1)
		# a pass without the listing never clears it
		self.fake.thread(self.th("inq"), count=1, provider="AirBNB", channel=self.ch())
		self.pull()
		self.assertEqual(self.inquiry(self.th("inq")), expected)
		# the same listing again: already read, Channex's live feed is not asked twice
		self.fake.thread(self.th("inq"), count=1, provider="AirBNB", meta=meta, channel=self.ch())
		calls = len(self.fake.calls)
		self.pull()
		self.assertEqual(self.live_feed_calls(calls), [])
		self.assertEqual(self.inquiry(self.th("inq")), expected)

	def test_an_unreadable_inquiry_pauses_on_429_and_is_given_up_after_three_tries(self):  # (m6)
		self.fake.thread(self.th("bdc"), count=1)
		self.pull()
		types = listed_on_airbnb(self, self.fake, self.ch())
		apt = LISTED[3][3]
		unread = {"adults": None, "channel": self.ch(), "check_in": None, "check_out": None, "children": None,
		          "infants": None, "listing_id": apt, "read": False, "room_type": types["APT"]}  # by its plan
		self.fake.live_feed["lf-apt"] = inquiry_event(self.th("inq"), "rt-APT")
		self.fake.live_feed_errors = [channex.ChannexRateLimited(429, "slow down", 60),
		                              channex.ChannexError(500, "boom")]
		self.fake.thread(self.th("inq"), count=1, provider="AirBNB", channel=self.ch(),
		                 meta={"listing_id": apt, "reservation_live_feed_event_id": "lf-apt"})
		# a 429 stops the pass, as for the messages: Channex is not asked again thread after thread
		self.assertEqual(self.pull(), {"paused": 60})
		self.assertFalse(frappe.db.exists(cmsg.DT, self.th("inq")))
		frappe.cache.delete_value(cmsg._OFF.format(connection=self.conn.name))
		out = self.pull()  # a 500: a failed try, no pause
		self.assertNotIn("paused", out)
		self.assertIsNone(frappe.cache.get_value(cmsg._OFF.format(connection=self.conn.name)))
		self.assertEqual(self.inquiry(self.th("inq")), dict(unread, tries=1))
		self.assertEqual(self.fake.live_feed_errors, [])  # both failures were met
		self.no_error_log_names(self.th("inq"))
		self.pull()  # Channex answers again
		self.assertEqual(self.inquiry(self.th("inq")), {
			"adults": 3, "channel": self.ch(), "check_in": "2026-12-31", "check_out": "2027-01-05",
			"children": 0, "infants": 0, "listing_id": apt, "read": True, "room_type": types["APT"]})

		# an event that never reads (another thread's): three tries, then never asked again
		self.fake.live_feed["lf-otro"] = inquiry_event(self.th("otro-hilo"), "rt-APT")
		self.fake.thread(self.th("mal"), count=1, provider="AirBNB", channel=self.ch(),
		                 meta={"listing_id": apt, "reservation_live_feed_event_id": "lf-otro"})
		for tries in (1, 2, 3):
			self.pull()
			self.assertEqual(self.inquiry(self.th("mal")), dict(unread, tries=tries))
		calls = len(self.fake.calls)
		self.pull()
		self.pull()
		self.assertEqual(self.live_feed_calls(calls), [])
		self.assertEqual(self.inquiry(self.th("mal")), dict(unread, tries=3))
		self.no_error_log_names(self.th("mal"))

	def test_an_unmapped_hotel_listing_has_no_room_type_and_a_host_listing_no_row(self):  # (m7)
		self.fake.thread(self.th("bdc"), count=1)
		self.pull()
		listed_on_airbnb(self, self.fake, self.ch())
		unmapped = "1000000000000000009"  # the hotel's on Channex, its plan in no Channel Room Mapping
		self.fake.channels[self.ch()]["rate_plans"].append(
			{"rate_plan_id": f"rp-{unmapped}", "settings": {"listing_id": unmapped}})
		self.fake.live_feed["lf-sin"] = inquiry_event(self.th("sin"), "rt-ninguno")
		self.fake.thread(self.th("sin"), count=1, provider="AirBNB", channel=self.ch(),
		                 meta={"listing_id": unmapped, "reservation_live_feed_event_id": "lf-sin"})
		self.fake.live_feed["lf-casa"] = inquiry_event(self.th("casa"), "rt-APT")
		self.fake.thread(self.th("casa"), count=1, provider="AirBNB", channel=self.ch(),
		                 meta={"listing_id": "2000000000000000001", "reservation_live_feed_event_id": "lf-casa"})
		self.pull()
		self.assertEqual(self.inquiry(self.th("sin")), {
			"adults": 3, "channel": self.ch(), "check_in": "2026-12-31", "check_out": "2027-01-05",
			"children": 0, "infants": 0, "listing_id": unmapped, "read": True, "room_type": None})
		self.assertFalse(frappe.db.exists(cmsg.DT, self.th("casa")))
		self.assertEqual([c[1] for c in self.live_feed_calls()], ["live_feed/lf-sin"])
		self.no_error_log_names(self.th("casa"))

	def test_message_webhook_without_data_queues_the_pull(self):
		from kamra.tests.test_channex_feed import ChannexWebhookTestCase
		for event in ("message", "message_thread_booking_assigned"):
			body = {"event": event, "property_id": "prop-ut", "user_id": None,
			        "timestamp": "2026-11-26T12:00:00Z"}
			with patch("frappe.enqueue") as enqueue:
				out = ChannexWebhookTestCase.post(self, body, {"X-Webhook-Secret": "ut-secret"})
			self.assertEqual(out, {"ok": True, "queued": True}, event)
			self.assertEqual(enqueue.call_count, 1, event)
			self.assertEqual(enqueue.call_args.args[0], "kamra.channel_messages.pull_messages")
			self.assertEqual(enqueue.call_args.kwargs["job_id"], f"ota-msgs::{self.conn.name}")
			self.assertTrue(enqueue.call_args.kwargs["deduplicate"])
		cron = frappe.get_hooks("scheduler_events")["cron"]["* * * * *"]
		self.assertIn("kamra.channel_messages.enqueue_message_pulls", cron)
