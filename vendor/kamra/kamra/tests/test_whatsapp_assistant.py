"""WhatsApp in coexistence with the WhatsApp Business app (HR-388): a voice
note and a photo come in with their type, a desk reply past the 24-hour
window goes out with the follow-up template on Graph v26.0, and what the
desk sends from the phone (an echo) pauses the assistant - but not an echo
Kamra already has. No HTTP: Meta's calls are intercepted and the webhook
gets a body signed with a test app secret. Names and texts are invented."""

import base64
import hashlib
import hmac
import io
import json
import os
import uuid
from datetime import timedelta
from unittest.mock import MagicMock, patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import add_to_date, get_datetime, now_datetime

from kamra import assistant_conversations as ac
from kamra import chat_images, privacy, whatsapp
from kamra import service_accounts as sa
from kamra import whatsapp_onboarding as wo
from kamra.tests.audit_fixtures import ensure_user

NOTICES: list[dict] = []
NUMBER = "59899000388"
OTHER = "59899000389"
APP_SECRET = "ut-app-secret-388"
REAL_POST_GRAPH = whatsapp._post_graph  # test (2) sends through it, to the HTTP layer


def photo(size=(60, 40), fmt="JPEG", exif=None, mode="RGB", **save) -> bytes:
	"""An image whose top left corner is red, on blue."""
	from PIL import Image
	img = Image.new(mode, size, (0, 0, 200, 255)[:len(mode)])
	img.paste((220, 0, 0, 255)[:len(mode)], (0, 0, size[0] // 2, size[1] // 2))
	out = io.BytesIO()
	img.save(out, format=fmt, **({"exif": exif} if exif else {}), **save)
	return out.getvalue()


def trap_photo(edge: int) -> bytes:
	"""A WebP of a few bytes that opens as edge x edge: one colour, whose pixels take no bits."""
	bits = (edge - 1) | (edge - 1) << 14 | sum(1 << 35 + 4 * code for code in range(5))
	body = b"\x2f" + bits.to_bytes(15, "little")
	chunk = b"WEBPVP8L" + len(body).to_bytes(4, "little") + body
	return b"RIFF" + len(chunk).to_bytes(4, "little") + chunk


def data_url(raw: bytes) -> str:
	return "data:image/jpeg;base64," + base64.b64encode(raw).decode()


def record_notice(body: dict) -> None:
	"""A kamra_on_guest_message hook, as kamra_uy would register it."""
	NOTICES.append(body)


class WhatsAppAssistantTestCase(IntegrationTestCase):
	def setUp(self):
		frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- test fixture
		frappe.local.lang = "en"
		self.tag = frappe.generate_hash(length=8)
		self.property = frappe.get_doc({"doctype": "Property", "property_name": "TEST WA " + self.tag,
			"country": "Uruguay", "currency": "USD"}).insert(ignore_permissions=True).name
		self.wa_id = "ut-wa-" + self.tag
		self.conn = frappe.get_doc({"doctype": "Channel Provider Connection", "property": self.property,
			"channel": "WhatsApp", "provider": "Meta Business", "active": 1,
			"phone_number": "+598 2900 0388", "external_account_id": self.wa_id,
			"waba_id": "ut-waba-" + self.tag, "meta_language": "es",
			"credentials": "ut-token", "webhook_secret": "ut-verify",
			"app_secret": APP_SECRET}).insert(ignore_permissions=True)
		self.graph = []
		p = patch.object(whatsapp, "_post_graph",
		                 lambda conn, payload: self.graph.append(payload) or (True, f"wamid.ut{self.tag}{len(self.graph)}"))
		p.start()
		self.addCleanup(p.stop)
		NOTICES.clear()
		p = patch.object(ac, "_hook_paths", return_value=[f"{__name__}.record_notice"])
		p.start()
		self.addCleanup(p.stop)
		p = patch.object(ac, "_after_commit", side_effect=lambda fn: fn())  # the hooks, at once
		p.start()
		self.addCleanup(p.stop)

	def tearDown(self):
		frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- test fixture teardown
		frappe.local.cache.pop("kamra_service_accounts", None)
		for key in ("type", "filename", "filecontent", "content_type", "display_content_as"):
			frappe.local.response.pop(key, None)  # a served audio
		frappe.db.rollback()
		super().tearDown()

	# --- fixtures ---------------------------------------------------------------

	def settings(self, whatsapp_mode):
		frappe.get_doc({"doctype": ac.SETTINGS, "property": self.property, "enabled": 1,
		                "mode_whatsapp": whatsapp_mode}).insert(ignore_permissions=True)

	def post(self, field, value):
		"""Meta's POST to the webhook: the raw body signed with the app secret."""
		return self.post_changes([{"field": field, "value": value}])

	def post_changes(self, changes, secret=APP_SECRET):
		"""The same with several changes; signed with another secret, or not at all (None)."""
		from frappe.app import make_form_dict
		from werkzeug.test import EnvironBuilder
		raw = json.dumps({"object": "whatsapp_business_account", "entry": [{
			"id": self.conn.waba_id, "changes": changes}]}).encode()
		headers = {"X-Hub-Signature-256": "sha256=" + hmac.new(
			secret.encode(), raw, hashlib.sha256).hexdigest()} if secret is not None else {}
		request = EnvironBuilder(method="POST", path="/api/method/kamra.whatsapp.webhook", data=raw,
			content_type="application/json", headers=headers).get_request()
		before = getattr(frappe.local, "request", None), frappe.local.form_dict
		frappe.local.request = request
		make_form_dict(request)
		frappe.set_user("Guest")  # nosemgrep: frappe-setuser -- test fixture: the endpoint's real caller
		try:
			return frappe.call("kamra.whatsapp.webhook", **frappe.form_dict)
		finally:
			frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- test fixture
			frappe.local.request, frappe.local.form_dict = before

	def message(self, number, kind="text", **content) -> dict:
		msg = {"from": number, "id": "wamid.in" + frappe.generate_hash(length=10), "type": kind,
		       "timestamp": str(int(now_datetime().timestamp())), **content}
		self.post("messages", {"messaging_product": "whatsapp",
		                       "metadata": {"phone_number_id": self.wa_id}, "messages": [msg]})
		return msg

	def rows(self, **filters) -> list:
		return frappe.get_all("WhatsApp Message", filters={"property": self.property, **filters},
		                      fields=["name", "direction", "message_type", "content", "meta_message_id"],
		                      order_by="creation asc")

	def row(self, number):
		return frappe.db.get_value(ac.DT, ac.row_name(self.property, "whatsapp", f"+{number}"), "*",
		                           as_dict=True)

	# --- (1) a voice note and a photo come in with their type -------------------

	def test_a_voice_note_and_a_photo_come_in_with_their_type(self):
		self.settings("Draft")
		voice = self.message(NUMBER, "audio", audio={"id": "1234567890", "mime_type": "audio/ogg"})
		photo = self.message(NUMBER, "image", image={"id": "media-2", "mime_type": "image/jpeg",
		                                             "caption": "La mancha de la alfombra"})
		got = {r.meta_message_id: (r.message_type, r.content) for r in self.rows()}
		self.assertEqual(got, {voice["id"]: ("Audio", "audio"),
		                       photo["id"]: ("Image", "La mancha de la alfombra")})
		self.assertEqual([(n["event_id"], n["message_type"]) for n in NOTICES],
		                 [(f"wa:{voice['id']}", "audio"), (f"wa:{photo['id']}", "image")])
		out = ac.context(property=self.property, channel="whatsapp", conversation=f"+{NUMBER}")
		self.assertEqual([(m["kind"], m["text"]) for m in out["messages"]],
		                 [("audio", ""), ("image", "La mancha de la alfombra")])

	# --- (2) past the 24-hour window: the follow-up template ---------------------

	def test_past_the_window_the_reply_goes_out_with_the_follow_up_template(self):
		self.settings("Draft")
		guest = frappe.get_doc({"doctype": "Guest", "first_name": "Lucía", "last_name": "Inventada",
		                        "phone": f"+{NUMBER}"}).insert(ignore_permissions=True).name
		self.message(NUMBER, text={"body": "¿Tienen cuna?"})
		old = add_to_date(now_datetime(), hours=-25)
		for r in self.rows(direction="Inbound"):
			frappe.db.set_value("WhatsApp Message", r.name, {"creation": old, "modified": old},
			                    update_modified=False)
		self.conn.db_set("tpl_followup", "seguimiento_consulta")

		sent = []

		def fake_post(url, json=None, headers=None, timeout=None):
			sent.append((url, json))
			return MagicMock(status_code=200, json=lambda: {"messages": [{"id": "wamid.tpl" + self.tag}]})

		import requests
		with patch.object(whatsapp, "_post_graph", REAL_POST_GRAPH), \
				patch.object(requests, "post", side_effect=fake_post):
			out = whatsapp.reply(self.property, NUMBER, "Sí, hay cuna.\nSin cargo.")

		self.assertEqual(whatsapp.GRAPH_VERSION, "v26.0")
		self.assertEqual(len(sent), 1)
		url, payload = sent[0]
		self.assertTrue(url.startswith("https://graph.facebook.com/v26.0/"), url)
		self.assertEqual((payload["type"], payload["to"], payload["template"]["name"]),
		                 ("template", NUMBER, "seguimiento_consulta"))
		self.assertEqual([p["text"] for p in payload["template"]["components"][0]["parameters"]],
		                 ["Lucía", "Sí, hay cuna. Sin cargo."])
		self.assertEqual((out["sent"], out["via"]), (True, "template"))
		self.assertEqual(frappe.db.get_value("WhatsApp Message", {"meta_message_id": "wamid.tpl" + self.tag},
		                                     ["message_type", "guest"]), ("Template", guest))
		self.assertEqual(ac.effective_state(self.row(NUMBER)), "paused")

	# --- (3) an echo from the phone pauses the assistant --------------------------

	def test_an_echo_from_the_phone_pauses_the_assistant_and_its_own_send_does_not(self):
		self.settings("Auto")
		self.message(NUMBER, text={"body": "¿Hay desayuno?"})
		self.assertEqual(ac.effective_state(self.row(NUMBER)), "active")
		stamp = int((now_datetime() - timedelta(minutes=10)).timestamp())
		echo = {"from": "59829000388", "to": NUMBER, "id": "wamid.echo" + self.tag,
		        "timestamp": str(stamp), "type": "text", "text": {"body": "Sí, de 7 a 10."}}
		value = {"messaging_product": "whatsapp", "metadata": {"phone_number_id": self.wa_id},
		         "message_echoes": [echo]}
		self.post("smb_message_echoes", value)

		out = self.rows(direction="Outbound")
		self.assertEqual([(r.meta_message_id, r.content) for r in out], [(echo["id"], "Sí, de 7 a 10.")])
		row = self.row(NUMBER)
		self.assertEqual((ac.effective_state(row), row.last_staff_reply_source), ("paused", "external"))
		self.assertEqual(get_datetime(row.state_until), whatsapp._at(stamp) + timedelta(hours=24))
		with self.assertRaises(ac.AssistantConflict) as caught:
			ac.send(property=self.property, channel="whatsapp", conversation=f"+{NUMBER}",
			        text="Le esperamos.", idempotency_key="turn:388")
		self.assertEqual(caught.exception.http_status_code, 409)

		self.post("smb_message_echoes", value)  # Meta sends it again: nothing new
		self.assertEqual(len(self.rows(direction="Outbound")), 1)

		# another guest, still active; Kamra's own send comes back as an echo: no pause
		self.message(OTHER, text={"body": "Hola"})
		whatsapp.send_text(self.property, OTHER, "Hola, ¿en qué le ayudamos?")
		mine = self.rows(direction="Outbound", to_number=OTHER)
		self.assertEqual(len(mine), 1)
		self.post("smb_message_echoes", {**value, "message_echoes": [{
			**echo, "to": OTHER, "id": mine[0].meta_message_id}]})
		self.assertEqual(len(self.rows(direction="Outbound", to_number=OTHER)), 1)
		other = frappe.db.get_value(ac.DT, ac.row_name(self.property, "whatsapp", f"+{OTHER}"), "*",
		                            as_dict=True)
		self.assertEqual((ac.effective_state(other), other.last_staff_reply_at), ("active", None))

	# --- (4) the signup never shows a secret -------------------------------------

	def test_a_network_error_in_the_signup_does_not_show_the_app_secret(self):
		import requests
		url = ("https://graph.facebook.com/v26.0/oauth/access_token?client_id=app-1"
		       "&client_secret=SECRETO-388&code=c")
		conf = {"kamra_whatsapp_app_id": "app-1", "kamra_whatsapp_app_secret": "SECRETO-388",
		        "kamra_whatsapp_es_config_id": "cfg-1", "kamra_whatsapp_verify_token": "vt"}
		down = requests.ConnectionError(f"HTTPSConnectionPool: Max retries exceeded with url: {url}")
		with patch.dict(frappe.conf, conf), patch.object(requests, "request", side_effect=down), \
				self.assertRaises(frappe.ValidationError) as caught:
			wo.exchange_code("c")
		self.assertNotIn("SECRETO-388", str(caught.exception))
		self.assertIn("ConnectionError", str(caught.exception))

	# --- (5) HR-391: a guest's voice note, for the assistant only, and only theirs ---

	def fake_graph(self, size, mime="audio/ogg; codecs=opus"):
		"""Meta's media endpoint (the details, then the file), without HTTP."""
		self.media_calls = []

		def get(conn, url, *, stream=False, timeout=8):
			self.media_calls.append(url)
			if not stream:  # the details; the file comes streamed
				return MagicMock(status_code=200, text="", json=lambda: {
					"url": "https://lookaside.fbsbx.com/ut/1234567890", "mime_type": mime,
					"file_size": size, "id": "1234567890", "messaging_product": "whatsapp"})
			return MagicMock(status_code=200, iter_content=lambda chunk_size=None: iter([b"OggS", b"-ut-391"]))
		return patch.object(whatsapp, "_get_graph", side_effect=get)

	def test_a_voice_note_reaches_only_its_own_conversation_for_seven_days_and_is_erased(self):
		self.settings("Draft")
		guest = frappe.get_doc({"doctype": "Guest", "first_name": "Lucía", "last_name": "Inventada",
		                        "phone": f"+{NUMBER}"}).insert(ignore_permissions=True).name
		self.message(OTHER, text={"body": "Hola"})  # another guest of the hotel, known
		voice = self.message(NUMBER, "audio", audio={"id": "1234567890", "mime_type": "audio/ogg; codecs=opus"})
		row = frappe.db.get_value("WhatsApp Message", {"meta_message_id": voice["id"]},
		                          ["name", "media_id", "media_mime", "guest"], as_dict=True)
		self.assertEqual((row.media_id, row.media_mime, row.guest), ("1234567890", "audio/ogg; codecs=opus", guest))
		mine = {"property": self.property, "channel": "whatsapp", "conversation": f"+{NUMBER}"}

		def audio():
			out = ac.context(**mine)["messages"]
			return [m for m in out if m["kind"] == "audio"]

		self.assertEqual([(m["id"], m["text"], m["media"]) for m in audio()], [(row.name, "", True)])
		other = frappe.get_doc({"doctype": "Property", "property_name": "TEST WA OTRO " + self.tag,
			"country": "Uruguay", "currency": "USD"}).insert(ignore_permissions=True).name
		acct = sa.create_service_account("TEST conserje " + self.tag, ["guest.messages"], [self.property])
		frappe.local.cache.pop("kamra_service_accounts", None)
		frappe.set_user(acct["user"])  # nosemgrep: frappe-setuser -- the assistant's key under test

		said = {"text": "Hola, ¿tienen estacionamiento?", "language": "es"}
		with self.fake_graph(size=12):
			for conversation, error in ((f"+{NUMBER[:-3]}999", frappe.PermissionError),  # unknown
			                            (f"+{OTHER}", frappe.DoesNotExistError)):  # another guest's
				args = {**mine, "conversation": conversation, "message_id": row.name}
				with self.assertRaises(error):
					ac.media(**args)
				with self.assertRaises(error):
					ac.transcript(**args, **said)
			with self.assertRaises(frappe.PermissionError):  # another hotel
				ac.media(**{**mine, "property": other}, message_id=row.name)
			with self.assertRaises(frappe.PermissionError):
				ac.transcript(**{**mine, "property": other}, message_id=row.name, **said)
			self.assertEqual(self.media_calls, [])  # nothing asked of Meta for any of them

			ac.media(**mine, message_id=row.name)
		served = frappe.local.response
		self.assertEqual((served["type"], served["content_type"], served["filecontent"], served["filename"]),
		                 ("download", "audio/ogg", b"OggS-ut-391", f"audio-{row.name}.ogg"))
		self.assertEqual(self.media_calls, [f"{whatsapp.GRAPH_BASE}/1234567890",
		                                    "https://lookaside.fbsbx.com/ut/1234567890"])
		self.assertEqual(ac.transcript(**mine, message_id=row.name, **said), {"message_id": row.name})
		self.assertEqual([(m["text"], m["media"]) for m in audio()], [(said["text"], True)])

		with self.fake_graph(size=17 * 1024 * 1024), self.assertRaises(whatsapp.MediaTooLarge) as caught:
			ac.media(**mine, message_id=row.name)
		self.assertEqual(caught.exception.http_status_code, 413)

		frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- fixture: Meta's 7 days pass
		frappe.db.set_value("WhatsApp Message", row.name, "creation", add_to_date(now_datetime(), days=-8),
		                    update_modified=False)
		frappe.set_user(acct["user"])  # nosemgrep: frappe-setuser -- the assistant's key under test
		with self.fake_graph(size=12), self.assertRaises(whatsapp.MediaGone) as caught:
			ac.media(**mine, message_id=row.name)
		self.assertEqual((caught.exception.http_status_code, self.media_calls), (410, []))
		self.assertEqual([(m["text"], m["media"]) for m in audio()], [(said["text"], False)])

		frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- fixture: the desk erases the guest
		privacy.erase_guest(guest)
		erased = frappe.db.get_value("WhatsApp Message", row.name,
		                             ["transcript", "transcript_language", "media_id"])
		self.assertFalse(any(erased), erased)

	def test_the_desk_plays_only_an_audio_inline_anything_else_downloads(self):
		"""HR-394: media_file opens on Kamra's origin, so only an audio mime
		plays inline; whatever else Meta names goes as a plain download."""
		voice = self.message(NUMBER, "audio", audio={"id": "1234567890", "mime_type": "audio/ogg"})
		name = frappe.db.get_value("WhatsApp Message", {"meta_message_id": voice["id"]})
		served = {}
		for mime in ("audio/ogg; codecs=opus", "text/html"):
			frappe.local.response = frappe._dict()
			with self.fake_graph(size=12, mime=mime):
				whatsapp.media_file(self.property, name)
			served[mime] = (frappe.local.response["content_type"], frappe.local.response["display_content_as"])
		self.assertEqual(served, {"audio/ogg; codecs=opus": ("audio/ogg", "inline"),
		                          "text/html": ("application/octet-stream", "attachment")})

	# --- (6) HR-391: Meta's refusals in words -----------------------------------

	def test_metas_refusals_reach_the_desk_and_the_assistant_in_words(self):
		def body(code):
			return json.dumps({"error": {"message": "(#%d) refused" % code, "type": "OAuthException",
			                             "code": code, "fbtrace_id": "ut"}})

		for code in (131030, 131047, 190):
			self.assertEqual(whatsapp.meta_error(400, body(code)), (code, whatsapp.META_ERRORS[code]))
		self.assertEqual(whatsapp.meta_error(400, body(4)),
		                 (4, "WhatsApp did not accept the message (code 4)."))
		self.assertEqual(whatsapp.meta_error(502, "<html>Bad Gateway</html>"),
		                 (None, "WhatsApp did not accept the message (HTTP 502)."))

		self.settings("Draft")
		self.message(NUMBER, text={"body": "¿Tienen cuna?"})
		draft = ac.suggest(property=self.property, channel="whatsapp", conversation=f"+{NUMBER}",
		                   text="Sí, hay cuna.")
		phrase = whatsapp.META_ERRORS[131030]
		import requests
		refused = MagicMock(status_code=400, text=body(131030))
		with patch.object(whatsapp, "_post_graph", REAL_POST_GRAPH), \
				patch.object(requests, "post", return_value=refused):
			out = whatsapp.send_text(self.property, NUMBER, "Hola")
			with self.assertRaises(ac.AssistantChannelError) as caught:
				ac.send_draft(property=self.property, channel="whatsapp", conversation=f"+{NUMBER}",
				              draft_id=draft["draft_id"], text="Sí, hay cuna.")
		self.assertEqual(out, {"sent": False, "detail": f"{phrase} (Meta 131030)"})
		failed = self.rows(direction="Outbound")
		self.assertEqual([frappe.db.get_value("WhatsApp Message", r.name, ["status", "error"]) for r in failed],
		                 [("Failed", f"{phrase} (Meta 131030)")] * 2)
		self.assertEqual(caught.exception.http_status_code, 502)
		self.assertIn(phrase, str(caught.exception))

	# --- (8) who calls is checked once, before any change is read ---------------

	def test_an_unsigned_notice_does_no_work_per_change_and_a_signed_one_all_comes_in(self):
		"""A 3-byte change cost a query each before its signature was looked at:
		a few KB from anyone held the server for seconds."""
		def connection(name, **secret):
			prop = frappe.get_doc({"doctype": "Property", "property_name": f"TEST WA {name} {self.tag}",
				"country": "Uruguay", "currency": "USD"}).insert(ignore_permissions=True).name
			frappe.get_doc({"doctype": "Channel Provider Connection", "property": prop, "channel": "WhatsApp",
				"provider": "Meta Business", "active": 1, "phone_number": "+598 2900 0389",
				"external_account_id": f"{self.wa_id}-{name}", "credentials": "ut-token",
				**secret}).insert(ignore_permissions=True)
			return prop

		def text(wa_id, body):
			return {"field": "messages", "value": {"metadata": {"phone_number_id": wa_id}, "messages": [{
				"from": NUMBER, "id": "wamid.in" + frappe.generate_hash(length=10), "type": "text",
				"text": {"body": body}}]}}

		other = connection("other", app_secret="ut-app-secret-other")
		bare = connection("bare")  # no app secret: takes nothing, and stops nobody else's
		mine, theirs = text(self.wa_id, "Hola"), text(f"{self.wa_id}-other", "Olá")
		unsecured = text(f"{self.wa_id}-bare", "Hi")

		def said(prop):
			return sorted(frappe.get_all("WhatsApp Message", pluck="content",
			                             filters={"property": prop, "direction": "Inbound"}))

		for secret in (None, "not-the-secret", ""):  # "": the key of a connection without one
			with self.subTest(secret=secret), \
					patch.object(whatsapp, "_connection_for", wraps=whatsapp._connection_for) as looked:
				self.assertEqual(self.post_changes([{}] * 1000 + [mine], secret), {"ok": True})
				looked.assert_not_called()
		self.assertEqual(said(self.property), [])

		self.post_changes([mine, theirs, unsecured, text(self.wa_id, "¿Tienen cuna?")])
		self.assertEqual((said(self.property), said(other), said(bare)), (["Hola", "¿Tienen cuna?"], [], []))
		self.post_changes([mine, theirs, unsecured], "ut-app-secret-other")
		self.assertEqual((len(said(self.property)), said(other), said(bare)), (2, ["Olá"], []))

	# --- (9) 98A: the images of the conversation --------------------------------

	def test_an_image_leaves_as_a_jpeg_of_ours_with_nothing_else_of_its_file(self):
		from PIL import Image
		exif = Image.Exif()
		exif[0x0112] = 6  # taken with the phone upright: the picture is on its side
		exif.get_ifd(0x8825).update({1: "S", 2: (34.0, 54.0, 0.0)})  # where it was taken
		raw = photo((3000, 2000), exif=exif, comment=b"ut-escondido") + b"<script>ut</script>"
		out = Image.open(io.BytesIO(chat_images.clean(raw)))
		self.assertEqual((out.format, out.size, dict(out.getexif())), ("JPEG", (1365, 2048), {}))
		self.assertNotIn(b"ut-escondido", chat_images.clean(raw))
		self.assertGreater(out.getpixel((1300, 50))[0], 150)  # upright, the red corner is the top right one
		self.assertLess(out.getpixel((50, 50))[0], 80)

		noise = Image.frombytes("RGB", (2600, 2600), os.urandom(2600 * 2600 * 3))
		big = io.BytesIO()
		noise.save(big, format="JPEG", quality=70)
		self.assertLessEqual(len(chat_images.clean(big.getvalue())), 1_000_000)

		clear = io.BytesIO()
		Image.new("RGBA", (50, 50), (0, 0, 0, 0)).save(clear, format="PNG")
		self.assertEqual(Image.open(io.BytesIO(chat_images.clean(clear.getvalue()))).getpixel((9, 9)), (255, 255, 255))
		several = {"save_all": True, "append_images": [Image.new("RGB", (60, 40))]}
		for fmt, more in (("WEBP", {}), ("GIF", several), ("MPO", several)):  # MPO: a phone's JPEG with two pictures
			self.assertEqual(chat_images.mime_of(chat_images.clean(photo(fmt=fmt, **more))), "image/jpeg", fmt)

		for bad in (b'<svg xmlns="http://www.w3.org/2000/svg"><script>1</script></svg>', b"this is not a photo.jpg",
		            photo(fmt="BMP"), photo((9000, 5000), fmt="PNG"), photo()[:300]):
			with self.assertRaises(chat_images.NotAnImage):
				chat_images.clean(bad)

	def test_a_photo_that_would_fill_the_memory_is_refused_without_opening_it(self):
		from PIL import Image, WebPImagePlugin
		self.assertEqual(Image.open(io.BytesIO(chat_images.clean(trap_photo(500)))).size, (500, 500))  # a real image
		scans = photo((64, 64)) + b"\xff\xda" * 100  # as one that is drawn in 101 passes
		with patch.object(WebPImagePlugin.WebPImageFile, "load") as opened, \
				patch.object(Image.Image, "draft") as started:
			for raw in (trap_photo(6320), scans):
				with self.assertRaises(chat_images.NotAnImage) as refused:
					chat_images.clean(raw)
				self.assertEqual(str(refused.exception), "The image is too large. Choose a smaller one.")
			opened.assert_not_called()
			started.assert_not_called()

	def fake_send(self, *answers):
		"""Meta's two calls of an image, media and messages: self.posted has the ones made. `answers`: what the
		messages give, in order (an exception, or an HTTP status)."""
		import requests
		self.posted, answers = [], list(answers)

		def post(url, headers=None, timeout=None, **request):
			self.posted.append((url.rsplit("/", 1)[-1], request))
			if url.endswith("/media"):
				return MagicMock(status_code=200, json=lambda: {"id": "777"})
			answer = answers.pop(0)
			if isinstance(answer, Exception):
				raise answer
			return MagicMock(status_code=answer, text="{}", json=lambda: {"messages": [{"id": f"wamid.img{self.tag}"}]})
		return patch.object(requests, "post", side_effect=post)

	def messages_sent(self) -> int:
		return len([1 for path, _request in self.posted if path == "messages"])

	def test_an_image_goes_out_once_and_what_may_have_gone_out_is_not_sent_again(self):
		import requests
		data, number = data_url(photo()), str(uuid.uuid4())

		def send(client_id, **more):
			return whatsapp.reply_image(property=self.property, number=NUMBER, data=data, client_id=client_id, **more)

		with self.fake_send(), self.assertRaises(frappe.ValidationError) as closed:
			send(number)  # the guest has not written today
		self.assertEqual((self.posted, str(closed.exception)), ([], whatsapp.META_ERRORS[131047]))
		self.message(NUMBER, text={"body": "¿Cómo es la habitación?"})
		with self.fake_send(200):
			first = send(number, caption=" La doble ")
			again = send(number, caption=" La doble ")
			self.assertEqual((first["sent"], again, self.messages_sent()), (True, first, 1))
			with self.assertRaises(frappe.ValidationError):
				send("not-a-number")
		sent = self.posted[1][1]["json"]
		self.assertEqual((sent["to"], sent["type"], sent["image"]), (NUMBER, "image", {"id": "777", "caption": "La doble"}))
		row = frappe.db.get_value("WhatsApp Message", first["id"], ["direction", "message_type", "content", "status",
			"meta_message_id"])
		self.assertEqual(row, ("Outbound", "Image", "La doble", "Sent", f"wamid.img{self.tag}"))
		last = whatsapp.thread(self.property, NUMBER)["messages"][-1]
		self.assertEqual((last["name"], last["media"], "media_file" in last), (first["id"], True, False))
		self.assertEqual(whatsapp.threads(self.property)[0]["last_type"], "Image")

		for cut in (requests.ReadTimeout("ut"), 502):  # it may be with the guest
			number = str(uuid.uuid4())
			with self.fake_send(cut):
				self.assertEqual([send(number), send(number)], [{"sent": False, "unsure": True}] * 2)
				self.assertEqual(self.messages_sent(), 1)
		number = str(uuid.uuid4())
		with self.fake_send(429, 200):  # it is not: the same number goes out when asked again
			with self.assertRaises(frappe.ValidationError):
				send(number)
			self.assertTrue(send(number)["sent"])

		number = str(uuid.uuid4())
		with self.fake_send(200), patch.object(ac, "staff_replied", side_effect=frappe.QueryDeadlockError("ut")):
			with self.assertRaises(frappe.QueryDeadlockError):
				send(number)  # it went out and could not be saved
			self.assertEqual((send(number)["sent"], self.messages_sent()), (True, 1))

		number, during = str(uuid.uuid4()), []
		with self.fake_send(200), patch.object(chat_images, "clean", side_effect=lambda raw: during.append(send(number)) or raw):
			self.assertTrue(send(number)["sent"])
		self.assertEqual(during, [{"sent": False, "busy": True}])

	def received(self, raw: bytes, mime="image/jpeg"):
		"""Meta gives `raw` for any media."""
		self.asked = []

		def get(conn, url, *, stream=False, timeout=8):
			self.asked.append(url)
			if not stream:
				return MagicMock(status_code=200, text="", json=lambda: {
					"url": "https://lookaside.fbsbx.com/ut", "mime_type": mime, "file_size": len(raw)})
			return MagicMock(status_code=200, iter_content=lambda chunk_size=None: iter([raw]))
		return patch.object(whatsapp, "_get_graph", side_effect=get)

	def file_of(self, message: str):
		name = frappe.db.get_value("File", {"attached_to_doctype": "WhatsApp Message", "attached_to_name": message})
		return frappe.get_doc("File", name) if name else None

	def test_a_received_photo_is_kept_for_who_reads_the_conversation_and_goes_with_it(self):
		guest = frappe.get_doc({"doctype": "Guest", "first_name": "Lucía", "last_name": "Inventada",
		                        "phone": f"+{NUMBER}"}).insert(ignore_permissions=True).name
		names = []
		with patch.object(frappe, "enqueue") as later:
			for i in range(2):
				msg = self.message(NUMBER, "image", image={"id": f"55{i}", "mime_type": "image/jpeg"})
				names.append(frappe.db.get_value("WhatsApp Message", {"meta_message_id": msg["id"]}))
			queued = [c.kwargs["messages"] for c in later.call_args_list if c.args[0] == "kamra.whatsapp.keep_images"]
		self.assertEqual(queued, [[names[0]], [names[1]]])

		with patch.object(frappe.db, "commit"), patch.object(frappe.db, "rollback"):
			frappe.set_user("Guest")  # nosemgrep: frappe-setuser -- the job runs as who Meta calls as
			with self.received(photo()):
				self.assertEqual(whatsapp.keep_images(names[:1]), [])
			with self.received(photo((80, 80))):
				whatsapp.keep_missed_images()  # the hourly pass: the one that was missing
				self.assertEqual(len(self.asked), 2)
				whatsapp.keep_missed_images()
				self.assertEqual(len(self.asked), 2)
			frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- test fixture
			with self.received(b""):
				whatsapp.media_file(self.property, names[0])
				self.assertEqual(self.asked, [])  # from its copy
		served = frappe.local.response
		self.assertEqual((served["content_type"], served["display_content_as"]), ("image/jpeg", "inline"))
		self.assertEqual(chat_images.mime_of(served["filecontent"]), "image/jpeg")

		files = [self.file_of(n) for n in names]
		self.assertEqual([(f.is_private, os.path.exists(f.get_full_path())) for f in files], [(1, True)] * 2)

		def opens(role: str) -> bool:
			user = frappe.get_doc({"doctype": "User", "email": f"ut-{frappe.scrub(role)}-{self.tag}@example.com",
				"first_name": role, "send_welcome_email": 0, "roles": [{"role": role}]}).insert(ignore_permissions=True).name
			frappe.set_user(user)  # nosemgrep: frappe-setuser -- who asks, under test
			try:
				self.assertTrue(frappe.has_permission("WhatsApp Message", "read"))  # both read the table
				return self.file_of(names[0]).is_downloadable()
			finally:
				frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- test fixture
		self.assertEqual((opens("Front Desk"), opens("Finance")), (True, False))

		# 90 days later, a message with nothing left but its photo; and the guest's erasure
		frappe.db.set_value("Property", self.property, "message_retention_days", 90)
		frappe.db.set_value("WhatsApp Message", names[1], {"creation": add_to_date(now_datetime(), days=-91),
			"content": "", "media_id": ""}, update_modified=False)
		frappe.db.after_commit.reset()
		with patch.object(frappe.db, "commit"):
			privacy.apply_message_retention()
		self.assertEqual([bool(self.file_of(n)) for n in names], [True, False])
		privacy.erase_guest(guest)
		frappe.db.after_commit.run()  # the disk goes with the commit
		self.assertEqual([(self.file_of(n), frappe.db.get_value("WhatsApp Message", n, "media_file") or "",
		                   os.path.exists(f.get_full_path())) for n, f in zip(names, files, strict=True)], [(None, "", False)] * 2)

	def test_the_same_photo_sent_twice_is_kept_both_times_and_one_outlives_the_other(self):
		with patch.object(frappe, "enqueue"):
			names = [frappe.db.get_value("WhatsApp Message", {"meta_message_id": self.message(
				NUMBER, "image", image={"id": f"66{i}", "mime_type": "image/jpeg"})["id"]}) for i in range(2)]
		with patch.object(frappe.db, "commit"), patch.object(frappe.db, "rollback"), self.received(photo((90, 70))):
			frappe.set_user("Guest")  # nosemgrep: frappe-setuser -- the job runs as who Meta calls as
			try:
				self.assertEqual(whatsapp.keep_images(names), [])
			finally:
				frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- test fixture
		first, second = map(self.file_of, names)
		self.assertEqual((first.is_private, second.is_private, first.content_hash), (1, 1, second.content_hash))
		first.delete(ignore_permissions=True)
		self.assertTrue(self.file_of(names[1]).get_content())

	def test_a_photo_of_the_history_is_one_message_whatever_comes_first(self):
		at = str(int(add_to_date(now_datetime(), days=-10).timestamp()))
		meta = {"metadata": {"phone_number_id": self.wa_id, "display_phone_number": "59829000388"}}

		def chats(mid):
			return {**meta, "history": [{"threads": [{"id": NUMBER, "messages": [
				{"from": NUMBER, "from_user_id": "UY.1", "id": mid, "timestamp": at, "type": "media_placeholder"}]}]}]}

		def alone(mid, field, **who):
			return {**meta, field: [{**who, "id": mid, "timestamp": at, "type": "image",
			                         "image": {"id": "991", "mime_type": "image/jpeg", "caption": "El balcón"}}]}

		theirs, ours = alone("wamid.h1" + self.tag, "messages", **{"from": NUMBER, "from_user_id": "UY.1"}), \
			alone("wamid.h2" + self.tag, "message_echoes", **{"from": "59829000388", "to": NUMBER})
		with patch.object(frappe.db, "commit"), patch.object(frappe.db, "rollback"), self.received(photo()), \
				patch.object(ac, "ring_guest_message") as bell:
			for value in (chats("wamid.h1" + self.tag), theirs, theirs, ours, chats("wamid.h2" + self.tag)):
				whatsapp.import_history(value)
			bell.assert_not_called()
		self.assertEqual(NOTICES, [])
		self.assertEqual({(r.meta_message_id, r.direction, r.message_type, r.content) for r in self.rows()}, {
			("wamid.h1" + self.tag, "Inbound", "Image", "El balcón"),
			("wamid.h2" + self.tag, "Outbound", "Image", "El balcón")})
		out = whatsapp.thread(self.property, NUMBER)
		self.assertEqual([m["media"] for m in out["messages"]], [True, True])  # ten days old, and here
		self.assertTrue(all(self.file_of(m["name"]) for m in out["messages"]))
		self.assertFalse(out["session_open"] or whatsapp.threads(self.property)[0]["unanswered"])
		self.assertLess(get_datetime(out["messages"][0]["creation"]), add_to_date(now_datetime(), days=-9))

	def test_a_message_meta_refuses_later_says_so_in_the_conversation(self):
		self.message(NUMBER, text={"body": "Hola"})
		whatsapp.reply(self.property, NUMBER, "Buenas tardes")
		mid = self.rows(direction="Outbound")[0].meta_message_id

		def told(status, **more):
			self.post("messages", {"metadata": {"phone_number_id": self.wa_id}, "statuses": [
				{"id": mid, "recipient_id": NUMBER, "status": status, **more}]})
			last = whatsapp.thread(self.property, NUMBER)["messages"][-1]
			return last["status"], last["error"]

		self.assertEqual(told("delivered"), ("Sent", None))
		self.assertEqual(told("failed", errors=[{"code": 131053, "title": "Media upload error"}]),
		                 ("Failed", "WhatsApp could not process the file. (Meta 131053)"))

	# --- the list of conversations (99A) ----------------------------------------

	def test_a_conversation_is_listed_however_many_messages_the_others_have(self):
		guest = frappe.get_doc({"doctype": "Guest", "first_name": "Ana", "last_name": self.tag}).insert(
			ignore_permissions=True)
		now = now_datetime()

		def said(n, number, minutes, direction="Inbound", **more):
			ends = {"from_number": number} if direction == "Inbound" else {"to_number": number}
			return {"name": f"ut{self.tag}{n}", "property": self.property, "direction": direction, "answered": 1,
			        "message_type": "Text", "content": f"m{n}", "creation": add_to_date(now, minutes=-minutes),
			        "from_number": None, "to_number": None, "guest": None, **ends, **more}

		rows = [
			said("a", "59899111111", 3000), said("b", "+59899111111", 2000, "Outbound", guest=guest.name),  # one guest
			said("c", "UY.1349", 4000, answered=0),
			*(said(i, NUMBER, i) for i in range(500)),
		]
		frappe.db.bulk_insert("WhatsApp Message", list(rows[0]), [tuple(r.values()) for r in rows])
		self.assertEqual([(t["number"], t["guest_name"], t["last_message"], t["unanswered"])
		                  for t in whatsapp.threads(self.property)], [
			("UY.1349", "UY.1349", "mc", True), (NUMBER, NUMBER, "m0", False),
			("+59899111111", guest.full_name, "mb", False)])
		with patch.object(whatsapp, "THREADS", 1):  # past the latest ones, only who waits
			self.assertEqual([t["number"] for t in whatsapp.threads(self.property)], ["UY.1349", NUMBER])

	def test_the_night_auditor_answers_whatsapp_and_housekeeping_does_not(self):
		self.message(NUMBER, text={"body": "Hola"})
		for role in ("Night Auditor", "Housekeeping"):
			user = ensure_user(f"ut.wa.{role.split()[0].lower()}@example.com", [role])
			frappe.set_user(user)  # nosemgrep: frappe-setuser -- the role under test
			if role == "Housekeeping":
				for refused in (lambda: whatsapp.threads(self.property), lambda: whatsapp.thread(self.property, NUMBER),
				                lambda: whatsapp.reply(self.property, NUMBER, "Hola")):
					self.assertRaises(frappe.PermissionError, refused)
				continue
			self.assertEqual([t["number"] for t in whatsapp.threads(self.property)], [NUMBER])
			self.assertEqual(whatsapp.thread(self.property, NUMBER)["messages"][0]["content"], "Hola")
			whatsapp.reply(self.property, NUMBER, "Buenas noches")
			self.assertEqual([p["text"]["body"] for p in self.graph], ["Buenas noches"])
