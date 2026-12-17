"""Starting a conversation from the desk (HR-430): who it goes to and
whether a paid template goes out. The platform message goes to THIS
booking's Channex booking and nothing goes out for another property's; on
WhatsApp the conversation-start template goes out only past the 24-hour
window, about a booking, with tpl_contact, and otherwise nothing reaches
Meta; the email goes only to the booking's guest. No HTTP: Channex's and
Graph's calls are intercepted. Names and texts are invented."""

import email
import json
from datetime import datetime, timezone
from email import policy
from unittest.mock import MagicMock, patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import add_days, nowdate

from kamra import assistant_conversations as ac
from kamra import channel_messages as cmsg
from kamra import guest_contact as gc
from kamra.channels import channex
from kamra.tests.test_channex_feed import _ChannexConnectionMixin

NUMBER = "59899000430"
GUEST_MAIL = "huesped-hr430-ut@example.com"
OTHER_MAIL = "otro-hr430-ut@example.com"


class FakeChannex:
	"""Channex for these tests: an empty thread list, and the booking-message
	POST answering with the thread it opened. Every call is recorded."""

	def __init__(self, thread_id: str):
		self.thread_id = thread_id
		self.calls: list[tuple] = []

	def __call__(self, conn, method, path, *, params=None, payload=None):
		self.calls.append((method, path, payload))
		if method == "GET" and path == "message_threads":
			return {"meta": {"page": 1, "limit": 100, "total": 0}, "data": []}
		if method == "POST" and path.startswith("bookings/") and path.endswith("/messages"):
			return {"data": {"type": "message", "id": "msg-430", "attributes": {
				"message": payload["message"]["message"], "sender": "property",
				"inserted_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")},
				"relationships": {"message_thread": {"data": {"type": "message_thread", "id": self.thread_id}}}}}
		raise AssertionError(f"FakeChannex: unexpected {method} {path}")


class GuestContactTestCase(_ChannexConnectionMixin, IntegrationTestCase):
	def setUp(self):
		super().setUp()
		self.tag = frappe.generate_hash(length=8)
		for key in (cmsg._OFF, cmsg._LIVE, cmsg._ERROR):
			frappe.cache.delete_value(key.format(connection=self.conn.name))
		frappe.db.delete(cmsg.DT, {"connection": self.conn.name})
		frappe.get_doc({"doctype": ac.SETTINGS, "property": self.property, "enabled": 1}).insert(
			ignore_permissions=True)

	def tearDown(self):
		frappe.local.outgoing_email_account = {}
		frappe.db.rollback()
		super().tearDown()

	# --- fixtures ---------------------------------------------------------------

	def guest(self, **fields) -> str:
		return frappe.get_doc({"doctype": "Guest", "first_name": "Lucía", "last_name": "Inventada",
		                       **fields}).insert(ignore_permissions=True).name

	def stay(self, property=None, room_type=None, guest=None, ota=None) -> str:
		"""A booking 10 days ahead (3 nights); with `ota`, made by a Channex revision of that site."""
		res = frappe.get_doc({"doctype": "Reservation", "property": property or self.property,
			"room_type": room_type or self.room_type, "guest": guest or self.guest(), "status": "Confirmed",
			"check_in_date": add_days(nowdate(), 10), "check_out_date": add_days(nowdate(), 13),
			"adults": 2}).insert(ignore_permissions=True).name
		if ota:
			frappe.get_doc({"doctype": "Channel Booking Revision", "revision_id": f"rev-{self.tag}-{res}",
				"connection": self.conn.name, "booking_id": f"bk-{self.tag}", "ota_name": ota,
				"status": "Acked", "results": json.dumps([{"result": "booked", "reservation": res}])}).insert(
				ignore_permissions=True)
		return res

	def other_property(self) -> tuple[str, str]:
		prop = frappe.get_doc({"doctype": "Property", "property_name": "TEST GC " + self.tag,
			"country": "Uruguay", "currency": "USD"}).insert(ignore_permissions=True).name
		rt = frappe.get_doc({"doctype": "Room Type", "property": prop, "room_type_code": "STD",
			"room_type_name": "Standard", "base_price": 100, "adults_capacity": 2}).insert(
			ignore_permissions=True).name
		return prop, rt

	def wa_connection(self, tpl_contact=None):
		return frappe.get_doc({"doctype": "Channel Provider Connection", "property": self.property,
			"channel": "WhatsApp", "provider": "Meta Business", "active": 1,
			"phone_number": "+598 2900 0430", "external_account_id": "ut-wa-" + self.tag,
			"waba_id": "ut-waba-" + self.tag, "meta_language": "es", "credentials": "ut-token",
			"webhook_secret": "ut-verify", "app_secret": "ut-secret-430",
			"tpl_contact": tpl_contact}).insert(ignore_permissions=True)

	# --- (1) the platform: THIS booking's Channex booking, nothing for another property's

	def test_ota_writes_on_this_bookings_channex_booking_and_never_on_another_propertys(self):
		res = self.stay(ota="BookingCom")
		# the index is running (its quiet first pass is behind it)
		frappe.get_doc({"doctype": cmsg.DT, "thread_id": f"th-old-{self.tag}", "property": self.property,
			"connection": self.conn.name, "provider": "BookingCom", "message_count": 2,
			"notified_count": 2, "last_sender": "guest"}).insert(ignore_permissions=True)
		tid = f"th-new-{self.tag}"
		fake = FakeChannex(tid)
		with patch.object(channex, "_request", side_effect=fake):
			out = gc.start_ota(self.property, res, "¿A qué hora piensan llegar?")
		self.assertEqual(out, {"thread": tid})
		posts = [c for c in fake.calls if c[0] == "POST"]
		self.assertEqual(posts, [("POST", f"bookings/bk-{self.tag}/messages",
		                          {"message": {"message": "¿A qué hora piensan llegar?"}})])
		row = frappe.db.get_value(cmsg.DT, tid, ["reservation", "channex_booking_id", "last_sender",
		                                         "notified_count", "message_count", "provider"], as_dict=True)
		self.assertEqual((row.reservation, row.channex_booking_id, row.last_sender, row.notified_count,
		                  row.message_count, row.provider),
		                 (res, f"bk-{self.tag}", "property", 1, 1, "BookingCom"))
		conv = frappe.db.get_value(ac.DT, ac.row_name(self.property, "ota", tid), "*", as_dict=True)
		self.assertEqual(ac.effective_state(conv), "paused")

		prop, rt = self.other_property()
		other = self.stay(property=prop, room_type=rt)
		fake.calls.clear()
		with patch.object(channex, "_request", side_effect=fake):
			with self.assertRaises(frappe.PermissionError):
				gc.start_ota(self.property, other, "Hola")
		self.assertEqual(fake.calls, [])

	def test_a_race_lost_after_the_message_went_out_sends_it_once_and_keeps_it_in_the_conversation(self):  # HR-522
		"""The first message opens a thread, and the minute's pull takes it in before the second go; then, a reply in it.
		Each loses once, with the message already at the guest's platform."""
		res, tid = self.stay(ota="BookingCom"), f"th-new-{self.tag}"
		self.addCleanup(setattr, frappe.local, "form_dict", frappe.local.form_dict)
		self.addCleanup(setattr, frappe.local, "request", getattr(frappe.local, "request", None))
		undo, steps_back, sent = frappe.db.rollback, ac.staff_replied, []

		def channex_answers(method, url, **kw):
			if method == "GET":  # the list of conversations, read on the way to the first message
				return MagicMock(status_code=200, headers={}, json=lambda: {"data": []})
			sent.append(url)
			at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")
			return MagicMock(status_code=200, headers={}, json=lambda: {"data": {
				"type": "message", "id": f"msg-{len(sent)}",
				"attributes": {"message": kw["json"]["message"]["message"], "sender": "property", "inserted_at": at},
				"relationships": {"message_thread": {"data": {"type": "message_thread", "id": tid}}}}})

		for cmd, ask in (
				("kamra.guest_contact.start_ota", lambda: gc.start_ota(self.property, res, "Buenas tardes")),
				("kamra.channel_messages.reply", lambda: cmsg.reply(self.property, tid, "Buenas tardes"))):
			with self.subTest(cmd=cmd):
				sent.clear()
				lost = []

				def loses_once(*args, lost=lost, **kwargs):
					if lost:
						return steps_back(*args, **kwargs)
					lost.append(1)
					undo(save_point="ut_hr522")
					if not frappe.db.exists(cmsg.DT, tid):
						frappe.get_doc({"doctype": cmsg.DT, "thread_id": tid, "property": self.property,
							"connection": self.conn.name, "provider": "BookingCom", "reservation": res,
							"message_count": 1, "notified_count": 1, "last_sender": "guest"}).insert(ignore_permissions=True)
					frappe.db.savepoint("ut_hr522")
					raise frappe.QueryDeadlockError("1213")

				frappe.db.savepoint("ut_hr522")
				frappe.local.request = frappe._dict(path=f"/api/method/{cmd}")
				frappe.local.form_dict = frappe._dict(cmd=cmd)
				with patch("requests.request", side_effect=channex_answers), \
						patch.object(ac, "staff_replied", side_effect=loses_once), \
						patch.object(frappe.db, "rollback",
						             lambda *, save_point=None: undo(save_point=save_point or "ut_hr522")):
					ask()
				self.assertEqual((lost, len(sent)), ([1], 1))
				row = frappe.db.get_value(cmsg.DT, tid, ["last_sender", "answered_guest_at"], as_dict=True)
				self.assertEqual((row.last_sender, bool(row.answered_guest_at)), ("property", True))
				conv = frappe.db.get_value(ac.DT, ac.row_name(self.property, "ota", tid), "*", as_dict=True)
				self.assertEqual(ac.effective_state(conv), "paused")
				frappe.db.set_value(cmsg.DT, tid, {"last_sender": "guest", "answered_guest_at": None})
				frappe.db.delete(ac.DT, {"name": conv.name})

	# --- (2) WhatsApp: the template only past the window, and nothing without one

	def test_whatsapp_uses_the_template_only_past_the_window_and_never_without_one(self):
		frappe.db.set_value("Property", self.property, "booking_language", "pt")
		guest = self.guest(phone=f"+{NUMBER}")
		res = self.stay(guest=guest)
		conn = self.wa_connection(tpl_contact="contacto_reserva")
		sent = []

		def fake_post(url, json=None, headers=None, timeout=None):
			sent.append(json)
			return MagicMock(status_code=200, json=lambda: {"messages": [{"id": f"wamid.{self.tag}{len(sent)}"}]})

		import requests
		with patch.object(requests, "post", side_effect=fake_post):
			# past the window (the guest never wrote): the template, in pt_BR
			out = gc.start_whatsapp(self.property, "A que horas pretende chegar?\nDeixamos o quarto pronto.",
			                        reservation=res)
			self.assertEqual(out, {"number": NUMBER, "via": "template"})
			self.assertEqual(len(sent), 1)
			tpl = sent[0]["template"]
			self.assertEqual((sent[0]["to"], tpl["name"], tpl["language"]["code"]),
			                 (NUMBER, "contacto_reserva", "pt_BR"))
			check_in, check_out = (frappe.db.get_value("Reservation", res, f) for f in
			                       ("check_in_date", "check_out_date"))
			self.assertEqual([p["text"] for p in tpl["components"][0]["parameters"]],
			                 ["Lucía", gc.stay_dates(check_in, check_out, "pt"),
			                  "A que horas pretende chegar? Deixamos o quarto pronto."])

			# inside the window (the guest wrote an hour ago): free text
			frappe.get_doc({"doctype": "WhatsApp Message", "property": self.property, "connection": conn.name,
				"direction": "Inbound", "from_number": NUMBER, "to_number": "59829000430",
				"message_type": "Text", "content": "Oi", "status": "Received"}).insert(ignore_permissions=True)
			out = gc.start_whatsapp(self.property, "Olá!", guest=guest)
			self.assertEqual(out["via"], "text")
			self.assertEqual((sent[1]["type"], sent[1]["text"]["body"]), ("text", "Olá!"))

			# past the window without tpl_contact, or without a booking: an error and nothing to Graph
			frappe.db.delete("WhatsApp Message", {"property": self.property, "direction": "Inbound"})
			conn.db_set("tpl_contact", None)
			with self.assertRaises(frappe.ValidationError):
				gc.start_whatsapp(self.property, "Hola", reservation=res)
			conn.db_set("tpl_contact", "contacto_reserva")
			# a guest whose only stay here was cancelled has no booking to write about
			lone = self.guest(phone="+59899000431")
			frappe.db.set_value("Reservation", self.stay(guest=lone), "status", "Cancelled")
			with self.assertRaises(frappe.ValidationError):
				gc.start_whatsapp(self.property, "Hola", guest=lone)
		self.assertEqual(len(sent), 2)

	# --- (3) email: only to the booking's guest; without an address, nothing queued

	def test_email_goes_only_to_the_bookings_guest_and_nothing_without_an_address(self):
		for name in frappe.get_all("Email Account", {"default_outgoing": 1}, pluck="name"):
			frappe.db.set_value("Email Account", name, "default_outgoing", 0)
		frappe.get_doc({"doctype": "Email Account", "email_account_name": "UT Contacto 430",
		                "email_id": "contacto430@example.com", "enable_outgoing": 1, "default_outgoing": 1,
		                "smtp_server": "smtp.example.com", "no_smtp_authentication": 1}).insert(ignore_permissions=True)
		frappe.local.outgoing_email_account = {}
		self.guest(email=OTHER_MAIL)  # another guest with an address: never this booking's
		res = self.stay(guest=self.guest(email=GUEST_MAIL))
		mine = {"reference_doctype": "Reservation", "reference_name": res}
		before = set(frappe.get_all("Email Queue", mine, pluck="name"))  # an app's booking confirmation, if any
		out = gc.start_email(self.property, "Hola Lucía:\n\nSu habitación ya está lista.", reservation=res)
		self.assertEqual(out, {"sent_to": GUEST_MAIL})
		queue = [n for n in frappe.get_all("Email Queue", mine, pluck="name") if n not in before]
		self.assertEqual(len(queue), 1)
		doc = frappe.get_doc("Email Queue", queue[0])
		self.assertEqual([r.recipient for r in doc.recipients], [GUEST_MAIL])
		msg = email.message_from_string(doc.message, policy=policy.default)
		html = next(p.get_content() for p in msg.walk() if p.get_content_type() == "text/html")
		self.assertIn("Su habitación ya está lista.", html)

		bare = self.stay(guest=self.guest())
		before = frappe.db.count("Email Queue")
		with self.assertRaises(frappe.ValidationError):
			gc.start_email(self.property, "Hola", reservation=bare)
		self.assertEqual(frappe.db.count("Email Queue"), before)
