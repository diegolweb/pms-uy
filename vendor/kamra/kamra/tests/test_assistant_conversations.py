"""The guest-messages assistant under Kamra's rules (HR-384): the notice of
a new guest message (ids, never the text), what the assistant may read, the
mode Kamra imposes on `send`, the pause after a staff reply, the scope of its
key and the hand-over to the desk. No HTTP: FakeChannex stands in for
channex._request and Meta's Graph call is patched. Names and texts are invented."""

import copy
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import add_days, get_datetime, now_datetime, nowdate

from kamra import assistant_conversations as ac
from kamra import channel_messages as cmsg
from kamra import service_accounts as sa
from kamra import whatsapp
from kamra.channels import channex
from kamra.mcp_tools import BY_NAME
from kamra.tests.test_channex_feed import _ChannexConnectionMixin
from kamra.tests.test_channex_messages import LISTED, SECRET, FakeMessages, inquiry_event, listed_on_airbnb

NOTICES: list[dict] = []
NUMBER = "59899000384"
PAUSE_CHECK = 25  # hours: past the 24-hour pause
BODY_KEYS = {"event_id", "property", "channel", "conversation", "provider", "reservation",
             "message_count", "message_type", "occurred_at"}


def record_notice(body: dict) -> None:
	"""A kamra_on_guest_message hook, as kamra_uy would register it."""
	NOTICES.append(body)


ANSWERS: list[dict] = []


def record_answer(body: dict) -> None:
	"""A kamra_on_staff_answer hook, as kamra_uy registers it (HR-393)."""
	ANSWERS.append(body)


def _utc_now() -> str:
	return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")


class FakeChannex(FakeMessages):
	"""FakeMessages plus each thread's messages, no_reply_needed, and a send
	that lands in the thread the way Channex shows it afterwards."""

	def __init__(self):
		super().__init__()
		self.sent = 0

	def say(self, tid, mid, sender, text, at="2026-11-26T12:00:00.000000"):
		self.msgs.setdefault(tid, []).append({"type": "message", "id": mid, "attributes": {
			"message": text, "sender": sender, "attachments": [], "inserted_at": at}})

	def __call__(self, conn, method, path, *, params=None, payload=None):
		tid = path.split("/")[1] if path.startswith("message_threads/") else ""
		if method == "GET" and tid and path.endswith("/messages"):
			self.calls.append((method, path, params, None))
			return {"data": copy.deepcopy(self.msgs.get(tid, [])), "meta": {}}
		if method == "POST" and path.endswith("/no_reply_needed"):
			self.calls.append((method, path, params, None))
			return {}
		if method == "POST" and path.endswith("/messages"):
			out = super().__call__(conn, method, path, params=params, payload=payload)
			self.sent += 1
			mid, at, text = f"msg-sent-{self.sent}", _utc_now(), payload["message"]["message"]
			out["data"]["id"], out["data"]["attributes"]["inserted_at"] = mid, at
			self.say(tid, mid, "property", text, at)
			attrs = (self.threads.get(tid) or {}).get("attributes")
			if attrs:  # Channex's list now shows the hotel's message last
				attrs["message_count"] += 1
				attrs["last_message"] = {"message": text, "attachments": [], "sender": "property",
				                         "inserted_at": at}
			return out
		return super().__call__(conn, method, path, params=params, payload=payload)


class AssistantConversationsTestCase(_ChannexConnectionMixin, IntegrationTestCase):
	def setUp(self):
		super().setUp()
		self.fake = FakeChannex()
		for key in (cmsg._OFF, cmsg._LIVE, cmsg._ERROR):
			frappe.cache.delete_value(key.format(connection=self.conn.name))
		frappe.db.delete(cmsg.DT, {"connection": self.conn.name})
		self.tag = frappe.generate_hash(length=8)
		NOTICES.clear()
		# kamra_uy's hook (HR-386) is not installed here: this module's recorder is
		p = patch.object(ac, "_hook_paths", return_value=[f"{__name__}.record_notice"])
		p.start()
		self.addCleanup(p.stop)
		# the hooks run after the commit; here, at once
		p = patch.object(ac, "_after_commit", side_effect=lambda fn: fn())
		p.start()
		self.addCleanup(p.stop)

	def tearDown(self):
		frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- test fixture teardown
		frappe.local.cache.pop("kamra_service_accounts", None)
		frappe.db.rollback()
		super().tearDown()

	# --- fixtures ---------------------------------------------------------------

	def th(self, n: str) -> str:
		return f"th-ia-{n}-{self.tag}"

	def settings(self, enabled=1, **modes):
		values = {"enabled": enabled, **{f"mode_{k}": v for k, v in modes.items()}}
		if frappe.db.exists(ac.SETTINGS, {"property": self.property}):
			frappe.db.set_value(ac.SETTINGS, self.property, values)
		else:
			frappe.get_doc({"doctype": ac.SETTINGS, "property": self.property, **values}).insert(
				ignore_permissions=True)

	def thread(self, tid, *, count, sender="guest", provider="BookingCom", booking=None, at=None):
		self.fake.thread(tid, count=count, sender=sender, provider=provider, booking=booking, at=at)

	def pull(self):
		with patch.object(frappe.db, "commit"), patch.object(channex, "_request", side_effect=self.fake):
			return cmsg.pull_messages(self.conn.name)

	def channex(self):
		return patch.object(channex, "_request", side_effect=self.fake)

	def posts(self) -> list:
		return [c for c in self.fake.calls if c[0] == "POST" and c[1].endswith("/messages")]

	def bells(self) -> list:
		return frappe.get_all("Kamra Notification", filters={"property": self.property, "module": "front-desk"},
		                      fields=["subject", "reference_name", "route"], order_by="creation asc")

	def row(self, channel, conversation):
		return frappe.db.get_value(ac.DT, ac.row_name(self.property, channel, conversation), "*",
		                           as_dict=True)

	def stay(self, booking_id=None, phone=None) -> str:
		guest = frappe.get_doc({"doctype": "Guest", "first_name": "Lucía", "last_name": "Inventada",
		                        **({"phone": phone} if phone else {})}).insert(ignore_permissions=True).name
		res = frappe.get_doc({"doctype": "Reservation", "property": self.property,
			"room_type": self.room_type, "guest": guest, "status": "Confirmed",
			"check_in_date": add_days(nowdate(), 10), "check_out_date": add_days(nowdate(), 13),
			"adults": 2}).insert(ignore_permissions=True).name
		if booking_id:
			frappe.get_doc({"doctype": "Channel Booking Revision", "revision_id": "rev-" + booking_id,
				"connection": self.conn.name, "booking_id": booking_id, "status": "Acked",
				"results": json.dumps([{"result": "booked", "reservation": res}])}).insert(
				ignore_permissions=True)
		return res

	def meta_line(self):
		self.wa_id = "ut-ia-" + self.tag
		frappe.get_doc({"doctype": "Channel Provider Connection", "property": self.property,
			"channel": "WhatsApp", "provider": "Meta Business", "active": 1,
			"phone_number": "+598 2900 0384", "external_account_id": self.wa_id,
			"credentials": "ut-token", "webhook_secret": "ut-verify"}).insert(ignore_permissions=True)
		self.graph = []
		p = patch.object(whatsapp, "_post_graph",
		                 lambda conn, payload: self.graph.append(payload) or (True, f"wamid.ut{len(self.graph)}"))
		p.start()
		self.addCleanup(p.stop)

	def inbound(self, text=None, kind="text", mid=None) -> str:
		msg = {"from": NUMBER, "id": mid or "wamid.in" + frappe.generate_hash(length=8), "type": kind,
		       "timestamp": "1764511385"}
		if kind == "text":
			msg["text"] = {"body": text}
		whatsapp._handle_inbound({"metadata": {"phone_number_id": self.wa_id}, "messages": [msg]})
		return msg["id"]

	def service_account(self) -> dict:
		acct = sa.create_service_account("TEST conserje " + self.tag, ["guest.messages"], [self.property])
		frappe.local.cache.pop("kamra_service_accounts", None)
		return acct

	def as_user(self, user):
		frappe.local.cache.pop("kamra_service_accounts", None)
		frappe.set_user(user)  # nosemgrep: frappe-setuser -- the caller under test

	# --- (1) the notice ---------------------------------------------------------

	def test_one_notice_per_new_guest_message_with_ids_and_no_text(self):
		self.settings(booking="Draft", expedia="Off", whatsapp="Draft")
		res = self.stay(booking_id=self.th("bk"))
		self.thread(self.th("1"), count=2, booking=self.th("bk"))
		self.pull()  # the quiet first pass
		self.assertEqual(NOTICES, [])

		self.thread(self.th("1"), count=3, booking=self.th("bk"))
		self.assertEqual(self.pull()["rang"], 1)  # Draft: the bell rings as before
		self.pull()  # seen again: nothing new
		self.assertEqual(len(NOTICES), 1)
		body = NOTICES[0]
		self.assertEqual(set(body), BODY_KEYS)
		self.assertEqual(body, {"event_id": f"ota:{self.th('1')}:3", "property": self.property,
		                        "channel": "ota", "conversation": self.th("1"), "provider": "BookingCom",
		                        "reservation": res, "message_count": 3, "message_type": "text",
		                        "occurred_at": "2026-11-26T12:03:00Z"})
		self.assertNotIn(SECRET, json.dumps(NOTICES))

		self.thread(self.th("2"), count=1, sender="system")  # Airbnb/Booking system line
		self.thread(self.th("3"), count=1, provider="Expedia")  # Expedia is Off
		self.assertEqual(self.pull()["rang"], 1)  # Expedia: the bell, as before
		self.assertEqual(len(NOTICES), 1)

		# the hotel answered from the extranet: paused, and the guest's next line is not told
		self.thread(self.th("1"), count=4, sender="property", booking=self.th("bk"), at=_utc_now())
		self.pull()
		self.thread(self.th("1"), count=5, booking=self.th("bk"))
		self.pull()
		self.assertEqual(len(NOTICES), 1)
		self.assertEqual(ac.effective_state(self.row("ota", self.th("1"))), "paused")

		# WhatsApp: a text (and Meta retrying its webhook), a voice note, STOP
		self.meta_line()
		wa_res = self.stay(phone=f"+{NUMBER}")
		tickets = frappe.db.count("Service Ticket", {"property": self.property})
		first = self.inbound("¿A qué hora es el check-in?")
		self.inbound("¿A qué hora es el check-in?", mid=first)
		self.inbound(kind="audio")
		self.inbound("STOP")
		wa = NOTICES[1:]
		self.assertEqual([(n["event_id"], n["message_type"]) for n in wa],
		                 [(f"wa:{first}", "text"), (wa[1]["event_id"], "audio")])
		self.assertEqual(wa[0], {"event_id": f"wa:{first}", "property": self.property, "channel": "whatsapp",
		                         "conversation": f"+{NUMBER}", "provider": "WhatsApp", "reservation": wa_res,
		                         "message_count": 1, "message_type": "text",
		                         "occurred_at": "2025-11-30T14:03:05Z"})
		self.assertNotIn("check-in", json.dumps(wa))
		# D-SIA-10: with the assistant on WhatsApp, no Service Ticket per text; off, as before
		self.assertEqual(frappe.db.count("Service Ticket", {"property": self.property}), tickets)
		self.settings(whatsapp="Off")
		self.inbound("Necesito toallas")
		self.assertEqual(len(NOTICES), 3)
		self.assertEqual(frappe.db.count("Service Ticket", {"property": self.property}), tickets + 1)

	# --- (2) what the assistant reads -------------------------------------------

	def test_context_hides_contact_notes_and_list_and_refuses_another_property(self):
		self.settings(booking="Draft")
		res = self.stay(booking_id=self.th("bk"))
		guest = frappe.db.get_value("Reservation", res, "guest")
		secrets = {"phone": "+598 99 000 385", "email": "lucia.inventada@example.com",
		           "id_number": "ID-38438438", "guest_notes": "Nota-interna-que-no-sale",
		           "blacklist_reason": "Motivo-de-lista-que-no-sale"}
		frappe.db.set_value("Guest", guest, {**secrets, "blacklisted": 1})
		self.thread(self.th("1"), count=3, booking=self.th("bk"))
		self.pull()
		self.fake.say(self.th("1"), "m-guest", "guest", "¿Hay desayuno?")
		self.fake.say(self.th("1"), "m-staff", "property", "Sí, de 7 a 10.", "2026-11-26T12:20:00.000000")
		self.fake.say(self.th("1"), "m-ia", "property", "Le esperamos.", "2026-11-26T12:21:00.000000")
		self.fake.say(self.th("1"), "m-sys", "system", "", "2026-11-26T12:22:00.000000")
		name = ac._ensure(self.property, "ota", self.th("1"), "BookingCom", res)
		frappe.db.set_value(ac.DT, name, "assistant_messages", json.dumps(["m-ia"]))
		other = frappe.get_doc({"doctype": "Property", "property_name": "TEST IA OTRO " + self.tag,
			"country": "Uruguay", "currency": "USD"}).insert(ignore_permissions=True).name
		other_conn = frappe.get_doc({"doctype": "Channel Manager Connection", "property": other,
			"provider": "Channex", "active": 1, "external_property_id": "prop-otro-ia",
			"webhook_secret": "ut-secret"}).insert(ignore_permissions=True).name
		frappe.get_doc({"doctype": cmsg.DT, "thread_id": self.th("otro"), "connection": other_conn,
			"property": other, "provider": "BookingCom", "message_count": 1,
			"last_sender": "guest"}).insert(ignore_permissions=True)

		acct = self.service_account()
		self.as_user(acct["user"])
		with self.channex():
			out = ac.context(property=self.property, channel="ota", conversation=self.th("1"))
		dump = json.dumps(out, default=str)
		for value in secrets.values():
			self.assertNotIn(value, dump)
		for key in ("phone", "email", "guest_notes", "blacklist", "id_number"):
			self.assertNotIn(key, dump)
		self.assertEqual([(m["id"], m["sender"], m["by"]) for m in out["messages"]],
		                 [("m-guest", "guest", None), ("m-staff", "property", "staff"),
		                  ("m-ia", "property", "assistant"), ("m-sys", "system", None)])
		self.assertEqual(out["reservation"]["first_name"], "Lucía")
		self.assertEqual(out["conversation"]["mode"], "draft")
		self.assertIsNone(out["conversation"]["whatsapp_window_open"])

		with self.channex():
			with self.assertRaises(frappe.PermissionError):  # another hotel
				ac.context(property=other, channel="ota", conversation=self.th("otro"))
			with self.assertRaises(frappe.PermissionError):  # another hotel's thread under ours
				ac.context(property=self.property, channel="ota", conversation=self.th("otro"))

	def test_context_of_an_airbnb_inquiry_names_its_listing_and_the_hotel_listings(self):  # HR-475
		self.settings(airbnb="Draft", booking="Draft", whatsapp="Draft")
		self.thread(self.th("0"), count=1)
		self.pull()
		ch = f"ch-ia-{self.tag}"
		types = listed_on_airbnb(self, self.fake, ch)
		tid = self.th("inq")
		self.fake.live_feed["lf-apt"] = inquiry_event(tid, "rt-APT")
		self.fake.thread(tid, count=1, provider="AirBNB", channel=ch,
		                 meta={"listing_id": LISTED[3][3], "reservation_live_feed_event_id": "lf-apt"})
		self.pull()
		with self.channex():
			conv = ac.context(property=self.property, channel="ota", conversation=tid)["conversation"]
		self.assertEqual(conv["listing"], {"room_type": types["APT"], "room_type_name": "Apartamento",
		                                   "check_in": "2026-12-31", "check_out": "2027-01-05",
		                                   "adults": 3, "children": 0, "infants": 0})
		self.assertEqual(conv["platform_room_types"], [  # cheapest first, then by name
			{"room_type": types[code], "room_type_name": name, "url": f"https://www.airbnb.com/rooms/{lid}"}
			for code, name, _price, lid in (LISTED[0], LISTED[1], LISTED[2], LISTED[3])])

		# the same thread once booked, a Booking.com thread and a WhatsApp conversation: as before
		res = self.stay(booking_id=self.th("bk"))
		self.fake.thread(tid, count=1, provider="AirBNB", channel=ch, booking=self.th("bk"))
		self.thread(self.th("bdc"), count=1)
		self.pull()
		self.assertEqual(frappe.db.get_value(cmsg.DT, tid, "reservation"), res)
		self.meta_line()
		self.inbound("Hola, ¿tienen lugar?")
		for args in ({"channel": "ota", "conversation": tid}, {"channel": "ota", "conversation": self.th("bdc")},
		             {"channel": "whatsapp", "conversation": f"+{NUMBER}"}):
			with self.channex():
				conv = ac.context(property=self.property, **args)["conversation"]
			self.assertTrue("listing" not in conv and "platform_room_types" not in conv, args)

	# --- (3) send: the mode is Kamra's ------------------------------------------

	def test_send_only_in_auto_and_active_once_per_key_and_not_taken_for_a_staff_reply(self):
		self.assertEqual((ac.AssistantConflict.http_status_code, ac.AssistantChannelError.http_status_code),
		                 (409, 502))
		self.settings(booking="Draft")
		self.thread(self.th("1"), count=1)
		self.pull()
		self.thread(self.th("1"), count=2)
		self.pull()
		args = {"property": self.property, "channel": "ota", "conversation": self.th("1")}
		with self.channex():
			with self.assertRaises(ac.AssistantConflict):  # Draft
				ac.send(**args, text="Hola", idempotency_key="turn:1")
			self.settings(booking="Auto")
			ac.pause(**args)
			with self.assertRaises(ac.AssistantConflict):  # paused from the inbox
				ac.send(**args, text="Hola", idempotency_key="turn:1")
			self.assertEqual(self.posts(), [])
			ac.resume(**args)
			first = ac.send(**args, text="Sí, hay desayuno.", idempotency_key="turn:1")
			again = ac.send(**args, text="Sí, hay desayuno.", idempotency_key="turn:1")
		self.assertEqual(first, {"message_id": "msg-sent-1", "duplicate": False})
		self.assertEqual(again, {"message_id": "msg-sent-1", "duplicate": True})
		self.assertEqual(len(self.posts()), 1)

		self.pull()  # Channex now shows the hotel's message last: not a reply from outside
		row = self.row("ota", self.th("1"))
		self.assertEqual((ac.effective_state(row), row.last_staff_reply_at), ("active", None))
		with self.channex():
			out = ac.context(**args)
		self.assertEqual([(m["id"], m["by"]) for m in out["messages"]], [("msg-sent-1", "assistant")])

	# --- (4) the pause ----------------------------------------------------------

	def test_staff_replies_pause_24_hours_and_a_draft_sent_from_the_inbox_does_not(self):
		self.settings(booking="Draft", whatsapp="Draft")
		for n in ("kamra", "fuera", "borrador"):
			self.thread(self.th(n), count=1)
		self.pull()
		later = now_datetime() + timedelta(hours=PAUSE_CHECK)

		with self.channex():
			cmsg.reply(property=self.property, thread=self.th("kamra"), text="Le respondemos ya.")
		row = self.row("ota", self.th("kamra"))
		self.assertEqual((ac.effective_state(row), row.last_staff_reply_source), ("paused", "kamra"))
		self.assertLess(abs(get_datetime(row.state_until) - (now_datetime() + timedelta(hours=24))),
		                timedelta(minutes=10))
		self.assertEqual(ac.effective_state(row, later), "active")

		self.thread(self.th("fuera"), count=2, sender="property", at=_utc_now())  # from the extranet
		self.pull()
		row = self.row("ota", self.th("fuera"))
		self.assertEqual((ac.effective_state(row), row.last_staff_reply_source), ("paused", "external"))
		self.assertEqual(ac.effective_state(row, later), "active")

		self.meta_line()
		self.inbound("Hola")
		whatsapp.reply(property=self.property, number=NUMBER, text="Hola, ¿en qué le ayudamos?")
		row = self.row("whatsapp", f"+{NUMBER}")
		self.assertEqual((ac.effective_state(row), row.last_staff_reply_source), ("paused", "kamra"))

		args = {"property": self.property, "channel": "ota", "conversation": self.th("borrador")}
		with self.channex():
			draft = ac.suggest(**args, text="Sí, hay cuna.", meta={"turn_id": "t-1"})
			with self.assertRaises(ac.AssistantConflict):
				ac.send_draft(**args, draft_id="otro", text="Sí, hay cuna.")
			out = ac.send_draft(**args, draft_id=draft["draft_id"], text="Sí, hay cuna sin cargo.")
		row = self.row("ota", self.th("borrador"))
		self.assertEqual((out["by"], ac.effective_state(row), row.last_staff_reply_at, row.draft_id),
		                 ("assistant", "active", None, None))
		self.assertIn(out["message_id"], json.loads(row.assistant_messages))

	# --- (5) the key's scope ----------------------------------------------------

	def test_the_guest_messages_scope_opens_the_contract_and_nothing_else(self):
		self.assertFalse(sa.scope_roles(["guest.messages"]) & {"Hotel Admin", "System Manager", "Administrator"})
		acct = self.service_account()
		self.as_user(acct["user"])
		account = sa.account_for()
		allowed = ["assistant_conversations.context", "assistant_conversations.suggest",
		           "assistant_conversations.send", "assistant_conversations.escalate",
		           "assistant_conversations.no_reply_needed", "assistant_conversations.create_request",
		           "assistant_conversations.media", "assistant_conversations.transcript",
		           "apps.property_profile", "api.property_locale", "guest_booking.search",
		           "api.booking_options"]
		for dotted in allowed:
			self.assertIsNone(sa.refusal(account, f"/api/method/kamra.{dotted}"), dotted)
		refused = [f"/api/method/kamra.{BY_NAME[t].dotted}" for t in (
			"guest_hold_booking", "guest_payment_link", "guest_confirm_booking", "find_reservations",
			"stay_detail")]
		refused += ["/api/method/kamra.channel_messages.reply", "/api/method/kamra.whatsapp.reply",
		            "/api/method/kamra.assistant_conversations.send_draft", "/api/resource/Guest",
		            "/api/method/kamra.whatsapp.media_file"]
		for path in refused:
			self.assertTrue(sa.refusal(account, path), path)
		for tool in ("guest_hold_booking", "guest_payment_link", "guest_confirm_booking",
		             "find_reservations", "stay_detail"):
			self.assertTrue(sa.tool_refusal(BY_NAME[tool]), tool)
		self.assertIsNone(sa.tool_refusal(BY_NAME["guest_search_stay"]))

		frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- fixture: a desk user
		desk = "ia.recepcion@example.com"
		if not frappe.db.exists("User", desk):
			frappe.get_doc({"doctype": "User", "email": desk, "first_name": "Recepción", "enabled": 1,
			                "send_welcome_email": 0, "roles": [{"role": "Front Desk"}]}).insert(
				ignore_permissions=True)
		self.as_user(desk)
		with self.assertRaises(frappe.PermissionError):
			ac.send(property=self.property, channel="ota", conversation=self.th("1"), text="Hola",
			        idempotency_key="turn:1")

	# --- (6) the hand-over ------------------------------------------------------

	def test_escalate_hands_over_rings_with_the_reason_and_blocks_send_until_resume(self):
		self.settings(booking="Auto")
		self.thread(self.th("1"), count=1)
		self.pull()
		self.thread(self.th("1"), count=2)
		self.assertEqual(self.pull()["rang"], 0)  # Auto and the assistant told: no bell yet
		self.assertEqual(len(NOTICES), 1)
		args = {"property": self.property, "channel": "ota", "conversation": self.th("1")}
		self.assertEqual(ac.escalate(**args, reason="upset", summary="Se queja del ruido."),
		                 {"state": "escalated"})
		self.assertEqual([(b.subject, b.reference_name, b.route) for b in self.bells()],
		                 [("Needs a person: the guest is upset", self.th("1"),
		                   f"/ota-messages?thread={self.th('1')}")])
		self.assertEqual(ac.detail(**args)["escalated_reason"], "upset")
		with self.channex():
			with self.assertRaises(ac.AssistantConflict):
				ac.send(**args, text="Hola", idempotency_key="turn:2")
			self.assertEqual(self.posts(), [])
			ac.resume(**args)
			self.assertFalse(ac.send(**args, text="Hola", idempotency_key="turn:2")["duplicate"])
		self.assertEqual(len(self.posts()), 1)

	def test_escalate_does_not_end_a_pause_from_the_inbox(self):
		"""HR-398 (A3): a pause the desk set lasts until they give the
		conversation back; a hand-over would end it after 24 hours."""
		self.settings(booking="Auto")
		self.thread(self.th("1"), count=1)
		self.pull()
		args = {"property": self.property, "channel": "ota", "conversation": self.th("1")}
		ac.pause(**args)
		with self.assertRaises(ac.AssistantConflict):
			ac.escalate(**args, reason="upset")
		row = self.row("ota", self.th("1"))
		self.assertEqual((row.state, row.state_until, row.escalated_reason), ("paused", None, None))
		self.assertEqual(ac.effective_state(row, now_datetime() + timedelta(hours=PAUSE_CHECK)), "paused")


	# --- (6b) HR-391: the desk's answer to «missing information», once ---------

	def test_the_desks_answer_to_missing_information_is_told_once_per_hand_over(self):
		ANSWERS.clear()
		hooks = {ac.STAFF_HOOK: [f"{__name__}.record_answer"]}
		p = patch.object(ac, "_hook_paths", side_effect=lambda hook=ac.HOOK: hooks.get(hook, []))
		p.start()
		self.addCleanup(p.stop)
		self.settings(booking="Draft")
		tid = self.th("mi")
		self.thread(tid, count=1)
		self.pull()
		args = {"property": self.property, "channel": "ota", "conversation": tid}

		ac.escalate(**args, reason="missing_info", summary="Falta: horario del desayuno")
		ac.staff_replied(self.property, "ota", tid, source="kamra", text="De 7 a 10")
		row = self.row("ota", tid)
		self.assertEqual(ANSWERS, [{"property": self.property, "channel": "ota", "conversation": tid,
		                            "provider": "BookingCom", "missing": "Falta: horario del desayuno",
		                            "source": "kamra", "at": ac._iso_local(row.last_staff_reply_at),
		                            "text": "De 7 a 10"}])
		ac.staff_replied(self.property, "ota", tid, source="external")  # the same hand-over: told already
		self.assertEqual(len(ANSWERS), 1)

		ac.escalate(**args, reason="topic", summary="Pide factura")  # not for missing information
		ac.staff_replied(self.property, "ota", tid, source="kamra", text="Se la enviamos.")
		self.assertEqual(len(ANSWERS), 1)

		ac.resume(**args)  # later: a new hand-over, answered with the assistant's draft completed
		draft = ac.suggest(**args, text="La cochera cuesta")
		ac.escalate(**args, reason="missing_info", summary="Falta: precio de la cochera: hay un borrador.")
		with self.channex():
			out = ac.send_draft(**args, draft_id=draft["draft_id"], text="La cochera cuesta 10 USD por noche.")
		self.assertEqual(len(ANSWERS), 2)
		self.assertEqual(ANSWERS[1], {"property": self.property, "channel": "ota", "conversation": tid,
		                              "provider": "BookingCom",
		                              "missing": "Falta: precio de la cochera: hay un borrador.",
		                              "source": "kamra", "at": out["at"],
		                              "text": "La cochera cuesta 10 USD por noche."})
		self.assertEqual(NOTICES, [])

	def test_a_draft_left_for_missing_information_goes_only_completed(self):
		# the guest would get a half-written reply ("About the long-stay discount:")
		self.settings(booking="Draft")
		tid = self.th("completa")
		self.thread(tid, count=1)
		self.pull()
		args = {"property": self.property, "channel": "ota", "conversation": tid}
		half = "Sobre el descuento por estadía larga:"
		draft = ac.suggest(**args, text=half)
		ac.escalate(**args, reason="missing_info", summary="Falta: el descuento por estadía larga: hay un borrador.")
		self.assertTrue(ac.detail(**args)["draft"]["to_complete"])
		with self.channex():
			for as_it_came in (half, "  Sobre el descuento\npor estadía larga:  "):
				with self.assertRaises(ac.AssistantConflict):
					ac.send_draft(**args, draft_id=draft["draft_id"], text=as_it_came)
		self.assertEqual((self.posts(), self.row("ota", tid).draft_id), ([], draft["draft_id"]))

		done = f"{half} un 10 % desde 7 noches."
		with self.channex():
			out = ac.send_draft(**args, draft_id=draft["draft_id"], text=done)
		self.assertEqual((out["text"], len(self.posts()), self.row("ota", tid).draft_id), (done, 1, None))

		# a draft left with a hand-over for any other reason goes as it came
		ac.resume(**args)
		draft = ac.suggest(**args, text="Llama ya al 911.")
		ac.escalate(**args, reason="safety", summary="Se siente mal: hay un borrador.")
		self.assertFalse(ac.detail(**args)["draft"]["to_complete"])
		with self.channex():
			ac.send_draft(**args, draft_id=draft["draft_id"], text="Llama ya al 911.")
		self.assertEqual(len(self.posts()), 2)

	def test_a_draft_left_for_missing_information_stays_to_complete_after_the_hand_over(self):
		# HR-414b: giving the conversation back, or its 24 hours, leave the draft as it was: still half-written
		self.settings(booking="Draft")
		tid = self.th("completa-tras")
		self.thread(tid, count=1)
		self.pull()
		args = {"property": self.property, "channel": "ota", "conversation": tid}
		half = "Sobre el descuento por estadía larga:"
		draft = ac.suggest(**args, text=half, meta={"turn_id": "t1"})
		ac.escalate(**args, reason="missing_info", summary="Falta: el descuento: hay un borrador.")
		ac.resume(**args)
		self.assertTrue(ac.detail(**args)["draft"]["to_complete"])
		with self.channex(), self.assertRaises(ac.AssistantConflict):
			ac.send_draft(**args, draft_id=draft["draft_id"], text=half)

		ac.escalate(**args, reason="missing_info", summary="Falta: el descuento: hay un borrador.")
		frappe.db.set_value(ac.DT, self.row("ota", tid).name, "escalated_at",
		                    now_datetime() - timedelta(hours=25))
		self.assertEqual(ac.detail(**args)["state"], "active")
		self.assertTrue(ac.detail(**args)["draft"]["to_complete"])
		with self.channex(), self.assertRaises(ac.AssistantConflict):
			ac.send_draft(**args, draft_id=draft["draft_id"], text=half)
		self.assertEqual(self.posts(), [])

		done = f"{half} un 10 % desde 7 noches."
		with self.channex():
			ac.send_draft(**args, draft_id=draft["draft_id"], text=done)
		self.assertEqual(len(self.posts()), 1)

		# a new draft is whole: it goes as it came, even if the caller's note carried Kamra's mark
		draft = ac.suggest(**args, text="El desayuno es de 7 a 10.", meta={ac.TO_COMPLETE_KEY: 1})
		self.assertFalse(ac.detail(**args)["draft"]["to_complete"])
		with self.channex():
			ac.send_draft(**args, draft_id=draft["draft_id"], text="El desayuno es de 7 a 10.")
		self.assertEqual(len(self.posts()), 2)

	# --- (7) second pass: the erasure and the assistant's own reply -------------

	def test_erasing_a_whatsapp_guest_leaves_neither_their_draft_nor_their_number(self):
		from kamra import privacy
		self.settings(whatsapp="Draft")
		self.meta_line()
		guest = frappe.get_doc({"doctype": "Guest", "first_name": "Lucía", "last_name": "Inventada",
		                        "phone": f"+{NUMBER}"}).insert(ignore_permissions=True).name
		self.inbound("¿Tienen cochera?")  # no reservation: only the number ties it to the guest
		number = f"+{NUMBER}"
		self.assertEqual(self.row("whatsapp", number).guest, guest)
		ac.suggest(property=self.property, channel="whatsapp", conversation=number, text="Sí, sin cargo.")

		privacy.erase_guest(guest)
		self.assertIsNone(self.row("whatsapp", number))
		self.assertEqual(frappe.get_all(ac.DT, filters={"conversation": ("in", ac._forms(number))}), [])
		self.assertEqual(frappe.get_all(ac.DT, filters={"draft_text": "Sí, sin cargo."}), [])

	def test_the_assistants_own_reply_does_not_pause_it_and_a_staff_reply_from_outside_does(self):
		self.settings(booking="Auto")
		tid = self.th("a2")
		self.fake.say(tid, "m-1", "guest", "Hola")
		self.thread(tid, count=1)
		self.pull()
		self.fake.say(tid, "m-2", "guest", "¿Hay desayuno?")
		self.thread(tid, count=2)
		self.pull()
		# the guest writes again, Channex has it, Kamra has not synced it, and the assistant answers
		self.fake.say(tid, "m-3", "guest", "¿Y cochera?")
		self.thread(tid, count=3)
		args = {"property": self.property, "channel": "ota", "conversation": tid}
		with self.channex():
			ac.send(**args, text="Sí a las dos.", idempotency_key="turn:a2")
		self.pull()  # Channex: one message more than told of, the hotel's last, with no id
		row = self.row("ota", tid)
		self.assertEqual((ac.effective_state(row), row.last_staff_reply_at), ("active", None))

		at = _utc_now()
		self.fake.say(tid, "m-staff", "property", "Le escribe recepción.", at)
		self.thread(tid, count=5, sender="property", at=at)  # from the extranet
		self.pull()
		row = self.row("ota", tid)
		self.assertEqual((ac.effective_state(row), row.last_staff_reply_source), ("paused", "external"))

	# --- HR-453: what waits for an answer ------------------------------------------

	def test_a_draft_answers_what_it_read_and_giving_the_conversation_back_tells_of_what_waits(self):
		self.settings(booking="Draft")
		self.thread(self.th("0"), count=1)
		self.pull()  # the quiet first pass
		tid = self.th("cruce")
		args = {"property": self.property, "channel": "ota", "conversation": tid}

		def ago(seconds: int) -> str:
			return (datetime.now(timezone.utc) - timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%S.%f")

		first, second = ago(300), ago(60)
		self.fake.say(tid, "g-1", "guest", "¿A qué hora es la entrada?", first)
		self.thread(tid, count=1, at=first)
		self.pull()
		with self.channex():
			read = ac.context(**args)["messages"][-1]["at"]
			draft = ac.suggest(**args, text="Desde las 14:00.", read_until=read)
		self.fake.say(tid, "g-2", "guest", "¿Y tienen cuna?", second)  # she writes again
		self.thread(tid, count=2, at=second)
		self.assertEqual((self.pull()["rang"], len(NOTICES)), (1, 2))
		with self.channex():
			ac.send_draft(**args, draft_id=draft["draft_id"], text="Desde las 14:00.")  # the old draft, as it was
			self.assertTrue(ac.context(**args)["conversation"]["guest_waiting"])
		self.assertEqual(self.pull()["rang"], 0)  # that message rang already

		def unanswered() -> bool:
			return cmsg._unanswered(frappe.db.get_value(cmsg.DT, tid, cmsg._FIELDS, as_dict=True))

		self.assertTrue(unanswered())
		with self.channex():
			cmsg.reply(property=self.property, thread=tid, text="Sí, hay cuna.")
			self.assertFalse(ac.context(**args)["conversation"]["guest_waiting"])
			ac.resume(**args)
			self.assertEqual(len(NOTICES), 2)  # nobody waits: nothing to tell
			ac.pause(**args)
		self.assertFalse(unanswered())
		third = _utc_now()
		self.fake.say(tid, "g-3", "guest", "¿Con cargo?", third)
		self.thread(tid, count=5, at=third)
		self.assertEqual((self.pull()["rang"], len(NOTICES)), (1, 2))  # the desk hears; the assistant is out
		with self.channex():
			ac.resume(**args)
		self.assertEqual(len(NOTICES), 3)
		self.assertEqual((NOTICES[-1]["conversation"], NOTICES[-1]["message_type"]), (tid, "text"))
		self.assertEqual(len({n["event_id"] for n in NOTICES}), 3)

	def test_an_automatic_message_neither_pauses_the_assistant_nor_answers_for_it(self):
		self.settings(booking="Draft")
		self.thread(self.th("0"), count=1)
		self.pull()
		tid = self.th("auto")
		at = datetime.now(timezone.utc) - timedelta(minutes=2)
		stamps = [(at + timedelta(seconds=s)).strftime("%Y-%m-%dT%H:%M:%S.%f") for s in (0, 0.4)]
		self.fake.say(tid, "g-1", "guest", "Llegamos tarde", stamps[0])
		self.fake.say(tid, "p-1", "property", "Mensaje recibido", stamps[1])
		self.thread(tid, count=2, sender="property", at=stamps[1])
		self.assertEqual((self.pull()["rang"], len(NOTICES)), (1, 1))
		with self.channex():
			out = ac.context(property=self.property, channel="ota", conversation=tid)
		self.assertEqual((out["conversation"]["state"], out["conversation"]["guest_waiting"]), ("active", True))
		self.assertEqual([m["by"] for m in out["messages"]], [None, "automatic"])

	def test_the_five_minute_bell_rings_only_for_a_waiting_guest_and_whatsapp_rings_per_message(self):
		self.settings(booking="Draft", whatsapp="Draft")
		self.meta_line()
		self.inbound("Hola, ¿tienen lugar?")
		self.assertEqual(len(self.bells()), 1)
		whatsapp.reply(property=self.property, number=NUMBER, text="Sí, ¿qué fechas?")  # 24 h of pause
		frappe.db.sql("update `tabAssistant Conversation` set pending_since = null, pending_rung = 0 "
		              "where property = %s", self.property)
		with patch.object(frappe.db, "commit"):
			ac.watch_pending()
		self.assertEqual(len(self.bells()), 1)  # H-2: the hotel's own reply rang as a new message
		self.inbound("Del 3 al 6")
		self.assertEqual(len(self.bells()), 2)  # the assistant is paused: the desk hears all the same
		self.assertTrue(whatsapp.threads(property=self.property)[0]["unanswered"])
		whatsapp.no_reply_needed(property=self.property, number=NUMBER)
		self.assertFalse(whatsapp.threads(property=self.property)[0]["unanswered"])
		self.inbound("Baja")  # "¿planta alta o baja?": the desk gets it
		self.assertEqual(len(self.bells()), 3)

		self.settings(booking="Draft", whatsapp="Auto")
		ac.resume(property=self.property, channel="whatsapp", conversation=f"+{NUMBER}")
		self.assertEqual(len(self.bells()), 3)
		frappe.db.set_value(ac.DT, self.row("whatsapp", f"+{NUMBER}").name, "pending_since",
		                    now_datetime() - timedelta(minutes=6))
		with patch.object(frappe.db, "commit"):
			ac.watch_pending()
			ac.watch_pending()
		self.assertEqual(len(self.bells()), 4)  # in Auto, once, when the assistant does nothing

	# --- HR-479b: a number of different people ----------------------------------

	def test_a_number_of_different_people_gives_the_assistant_nobodys_booking(self):  # HR-479b
		self.settings(whatsapp="Draft")
		self.meta_line()
		phone = f"+{NUMBER}"

		def said(res: str) -> None:
			guest = frappe.db.get_value("Reservation", res, "guest")
			frappe.get_doc({"doctype": "WhatsApp Message", "property": self.property, "direction": "Inbound",
				"from_number": NUMBER, "to_number": "59829000384", "content": "¿A qué hora es el check-in?",
				"reservation": res, "guest": guest}).insert(ignore_permissions=True)
			frappe.get_doc({"doctype": "Service Ticket", "property": self.property, "reservation": res,
				"subject": "Cuna en la habitación", "category": "Housekeeping", "source": "AI Agent",
				"status": "Open"}).insert(ignore_permissions=True)

		# one person on the number: the booking of their earlier messages stays
		mine = self.stay(phone=phone)
		said(mine)
		out = ac.context(property=self.property, channel="whatsapp", conversation=phone)
		self.assertEqual(out["reservation"]["first_name"], "Lucía")
		self.assertEqual(out["requests"], ["Cuna en la habitación"])

		# someone else, with another name, booked with the same number
		other = frappe.get_doc({"doctype": "Guest", "first_name": "Marta", "last_name": "Supuesta",
		                        "phone": phone}).insert(ignore_permissions=True).name
		frappe.get_doc({"doctype": "Reservation", "property": self.property, "room_type": self.room_type,
			"guest": other, "status": "Confirmed", "check_in_date": add_days(nowdate(), 20),
			"check_out_date": add_days(nowdate(), 22), "adults": 1}).insert(ignore_permissions=True)
		out = ac.context(property=self.property, channel="whatsapp", conversation=phone)
		self.assertIsNone(out["reservation"])
		self.assertEqual(out["requests"], [])
		self.assertNotIn("Lucía", json.dumps(out["reservation"], default=str))
