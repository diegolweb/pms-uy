"""El conserje desde Kamra (HR-386): el aviso de cada mensaje nuevo, los reintentos, los ajustes, la supresión por
reserva, el candado de Booking.com y la señal del vigía. Contra Kamra de verdad y un conserje falso (la sesión HTTP de
kamra_uy.conserje.outbox): 0 $ y sin red.

Lo corre `bench run-tests --module kamra_uy.tests.test_conserje` (en el gate, HR_GATE_MODULES). Cada test vive en el
savepoint de AuditTestCase: lo que escribe se deshace al acabar.
"""

import json
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

import frappe
from frappe.utils import add_days, nowdate
from kamra import privacy
from kamra.tests.audit_fixtures import AuditTestCase, make_guest, make_reservation, make_room_type

from kamra_uy.conserje import health as conserje_health
from kamra_uy.conserje import outbox, settings
from kamra_uy.health import vigia
from kamra_uy.payments.tests.fixtures import make_uy_property
from kamra_uy.pure import core_signature

CONSERJE = "http://conserje.test"
SECRET = "secreto-de-prueba-conserje-no-es-real-01"
PROP = "UT Conserje"
PROP_PATH = "UT%20Conserje"
NOW = datetime(2026, 12, 1, 10, 0, 0)
CONTRACT_KEYS = {"event_id", "property", "channel", "conversation", "provider", "reservation", "message_count",
                 "message_type", "occurred_at"}
STATUS = {"spend_month_usd": 1.5, "cap_usd": 100, "over_cap": False, "last_event_at": None, "last_turn_at": None,
          "settings_updated_at": "2026-12-01T09:00:00Z", "greeting_languages": ["es"]}


class _Resp:
	def __init__(self, status: int, body):
		self.status_code = status
		self.content = json.dumps(body).encode()


class FakeConserje:
	"""Contesta como el contrato (services/conserje/openapi.yaml) salvo lo que se le encola en `replies`."""

	def __init__(self):
		self.calls, self.replies = [], []
		self.health = (200, {"ok": True, "db": "up"})
		self.status = (200, dict(STATUS))

	def request(self, method, url, data=None, headers=None, timeout=None):
		path = url[len(CONSERJE):]
		self.calls.append({"method": method, "path": path, "headers": dict(headers or {}), "raw": data,
		                   "json": json.loads(data) if data else None})
		if path == "/v1/health":
			return _Resp(*self.health)
		if self.replies:
			reply = self.replies.pop(0)
			if isinstance(reply, BaseException):
				raise reply
			return _Resp(*reply)
		if path == "/v1/events/guest-message":
			return _Resp(202, {"accepted": True})
		if path.endswith("/settings"):
			return _Resp(200, {"updated_at": "2026-12-01T10:00:00Z"})
		if path.endswith("/erase"):
			return _Resp(200, {"memories": 1, "turns": 2})
		if path.endswith("/status"):
			return _Resp(*self.status)
		return _Resp(404, {"code": "not_found"})

	def sent(self, path_end: str) -> list:
		return [c for c in self.calls if c["path"].endswith(path_end)]


def notice(n: int = 3, **over) -> dict:
	return {"event_id": f"ota:th-ut-conserje:{n}", "property": PROP, "channel": "ota",
	        "conversation": "th-ut-conserje", "provider": "BookingCom", "reservation": None, "message_count": n,
	        "message_type": "text", "occurred_at": "2026-12-01T09:59:00Z", **over}


class ConserjeCase(AuditTestCase):
	properties = (PROP,)

	def setUp(self):
		super().setUp()
		make_uy_property(PROP)
		self.room_type = make_room_type(PROP, "CNS")
		for doctype in (outbox.DT, outbox.SETTINGS, "Messaging Assistant Settings", "Error Log"):
			frappe.db.delete(doctype)
		self.conf = self._stack.enter_context(patch.dict(frappe.local.conf, {
			"conserje_base_url": CONSERJE + "/", "conserje_signing_secret": SECRET}))
		self.fake = FakeConserje()
		self._stack.enter_context(patch.object(outbox, "_session", return_value=self.fake))
		self.enqueue = self._stack.enter_context(patch.object(frappe, "enqueue", MagicMock()))
		self.clock = [NOW]
		self._stack.enter_context(patch.object(outbox, "now_datetime", side_effect=lambda: self.clock[0]))

	def later(self, seconds: int) -> None:
		self.clock[0] = self.clock[0] + timedelta(seconds=seconds)

	def row(self, name: str):
		return frappe.db.get_value(outbox.DT, name, "*", as_dict=True)

	def assistant(self, enabled: int = 1, **modes) -> str:
		return frappe.get_doc({"doctype": "Messaging Assistant Settings", "property": PROP, "enabled": enabled,
		                       **{f"mode_{k}": v for k, v in modes.items()}}).insert(ignore_permissions=True).name

	@staticmethod
	def verified(call: dict) -> bool:
		"""La firma casa con los bytes enviados (el reloj del cliente es el real: se verifica en su propio `t`)."""
		header = call["headers"].get("X-HR-Signature") or ""
		t = int(header.split(",")[0][2:] or 0)
		return core_signature.verify(SECRET, header, call["raw"] or b"", t) == (True, "ok")


class NoticeTestCase(ConserjeCase):
	def test_the_notice_goes_once_with_only_the_contract_keys(self):
		outbox.on_guest_message(notice())
		self.enqueue.assert_called_once_with("kamra_uy.conserje.outbox.accept", queue="short", body=notice())

		outbox.accept(notice())
		outbox.accept(notice())
		posts = self.fake.sent("/v1/events/guest-message")
		self.assertEqual(len(posts), 1)
		self.assertEqual(set(posts[0]["json"]), CONTRACT_KEYS)
		self.assertFalse({"text", "message", "content"} & set(posts[0]["json"]))
		self.assertEqual(posts[0]["headers"]["Idempotency-Key"], "ota:th-ut-conserje:3")
		self.assertTrue(self.verified(posts[0]))
		self.assertEqual(frappe.db.count(outbox.DT, {"kind": "guest_message"}), 1)
		row = self.row("ota:th-ut-conserje:3")
		self.assertEqual((row.status, row.body), ("Sent", None))

	def test_without_the_url_nothing_happens(self):
		self.conf.pop("conserje_base_url")
		outbox.on_guest_message(notice())
		outbox.accept(notice())
		self.enqueue.assert_not_called()
		self.assertEqual(self.fake.calls, [])
		self.assertEqual(frappe.db.count(outbox.DT), 0)


class RetryTestCase(ConserjeCase):
	def test_it_retries_with_the_same_key_and_a_duplicate_is_sent(self):
		self.fake.replies = [(503, {}), (503, {}), (200, {"duplicate": True})]
		outbox.accept(notice())
		key = "ota:th-ut-conserje:3"
		row = self.row(key)
		self.assertEqual((row.status, row.attempts, row.last_code), ("Pending", 1, 503))
		self.assertEqual(row.next_attempt_at, NOW + timedelta(seconds=60))

		self.assertIsNone(outbox.deliver(key))  # todavía no toca
		self.later(60)
		outbox.retry_due()
		row = self.row(key)
		self.assertEqual((row.status, row.attempts), ("Pending", 2))
		self.assertEqual(row.next_attempt_at, self.clock[0] + timedelta(seconds=300))

		self.later(300)
		outbox.deliver(key)
		self.assertEqual(self.row(key).status, "Sent")
		posts = self.fake.sent("/v1/events/guest-message")
		self.assertEqual([p["headers"]["Idempotency-Key"] for p in posts], [key] * 3)
		self.assertEqual({p["raw"] for p in posts}, {posts[0]["raw"]})

	def test_after_the_last_wait_it_fails_and_a_401_fails_at_once(self):
		self.fake.replies = [ConnectionError("down")] * 6
		outbox.accept(notice())
		key = "ota:th-ut-conserje:3"
		for wait in outbox.BACKOFF:
			self.assertEqual(self.row(key).status, "Pending")
			self.later(wait)
			outbox.deliver(key)
		row = self.row(key)
		self.assertEqual((row.status, row.attempts, row.body, row.last_error), ("Failed", 6, None, "ConnectionError"))

		self.fake.replies = [(401, {"code": "unauthorized"})]
		outbox.accept(notice(4))
		row = self.row("ota:th-ut-conserje:4")
		self.assertEqual((row.status, row.last_code, row.body), ("Failed", 401, None))
		self.assertTrue(frappe.db.exists("Error Log", {"method": "Conserje: guest_message rechazado (401)"}))

	def test_the_erasure_never_gives_up(self):
		settings.ensure(PROP)
		outbox._insert("erase:AAL-UT:UT Conserje", outbox.ERASE, PROP,
		               json.dumps({"erase_id": "AAL-UT:UT Conserje", "reservations": [], "conversations": []}))
		frappe.db.set_value(outbox.DT, "erase:AAL-UT:UT Conserje", "attempts", len(outbox.BACKOFF))
		self.fake.replies = [(503, {})]
		outbox.deliver("erase:AAL-UT:UT Conserje")
		row = self.row("erase:AAL-UT:UT Conserje")
		self.assertEqual((row.status, row.attempts), ("Pending", len(outbox.BACKOFF) + 1))
		self.assertEqual(row.next_attempt_at, NOW + timedelta(seconds=21600))

	def test_a_401_on_the_erasure_is_retried_and_keeps_its_body(self):
		settings.ensure(PROP)
		body = json.dumps({"erase_id": "AAL-UT:UT Conserje", "reservations": [], "conversations": []})
		outbox._insert("erase:AAL-UT:UT Conserje", outbox.ERASE, PROP, body)
		self.fake.replies = [(401, {"code": "unauthorized"})]
		outbox.deliver("erase:AAL-UT:UT Conserje")
		row = self.row("erase:AAL-UT:UT Conserje")
		self.assertEqual((row.status, row.attempts, row.last_code, row.body), ("Pending", 1, 401, body))
		self.assertEqual(row.next_attempt_at, NOW + timedelta(seconds=60))


class SettingsTestCase(ConserjeCase):
	def test_saving_the_settings_pushes_the_founders_greeting_and_sonnet(self):
		self.assertEqual(settings.ensure(PROP), "creado")
		self.assertEqual(settings.ensure(PROP), "igual")
		key = f"settings:{PROP}"
		self.assertEqual(self.row(key).status, "Pending")
		self.enqueue.assert_any_call("kamra_uy.conserje.outbox.deliver", queue="short", name=key,
		                             enqueue_after_commit=True)
		outbox.deliver(key)
		(put,) = self.fake.sent("/settings")
		self.assertEqual((put["method"], put["path"]), ("PUT", f"/v1/properties/{PROP_PATH}/settings"))
		self.assertTrue(self.verified(put))
		body = put["json"]
		self.assertEqual(body["greeting"], {"es": {
			"with_name": "Hola {nombre}, soy el asistente virtual del Hotel Roosevelt",
			"without_name": "Hola, soy el asistente virtual del Hotel Roosevelt"}})
		self.assertEqual((body["handoff_notice"], body["emergency_notice"]), ({}, {}))
		self.assertEqual((body["model"], body["retention_days"]), ("claude-sonnet-5-5", 90))
		self.assertEqual((body["monthly_cap_usd"], body["max_auto_replies_per_hour"]), (100, 6))
		pushed = frappe.db.get_value(outbox.SETTINGS, PROP, ["pushed_at", "push_status"], as_dict=True)
		self.assertEqual((pushed.pushed_at, pushed.push_status), (NOW, "ok"))
		self.assertEqual(self.row(key).status, "Sent")

	def test_a_new_retention_pushes_them_again(self):
		settings.ensure(PROP)
		outbox.deliver(f"settings:{PROP}")
		prop = frappe.get_doc("Property", PROP)
		prop.message_retention_days = 30
		prop.save(ignore_permissions=True)
		self.assertEqual(self.row(f"settings:{PROP}").status, "Pending")
		outbox.deliver(f"settings:{PROP}")
		self.assertEqual(self.fake.sent("/settings")[-1]["json"]["retention_days"], 30)

	def test_a_greeting_without_its_pair_or_its_name_is_refused(self):
		doc = frappe.get_doc({"doctype": outbox.SETTINGS, "property": PROP, "greeting_pt_with_name": "Olá {nombre}"})
		self.assertRaises(frappe.ValidationError, doc.insert, ignore_permissions=True)
		doc = frappe.get_doc({"doctype": outbox.SETTINGS, "property": PROP, "greeting_en_with_name": "Hi",
		                      "greeting_en_without_name": "Hi"})
		self.assertRaises(frappe.ValidationError, doc.insert, ignore_permissions=True)


class EraseTestCase(ConserjeCase):
	def stay(self) -> tuple[str, str]:
		guest = make_guest("UT Huesped Borrable")
		res = make_reservation(PROP, self.room_type, add_days(nowdate(), 10), add_days(nowdate(), 12), guest=guest).name
		return guest, res

	def test_the_erasure_goes_to_the_conserje_by_reservation(self):
		settings.ensure(PROP)
		guest, res = self.stay()
		conn = frappe.get_doc({"doctype": "Channel Manager Connection", "property": PROP, "provider": "Channex",
		                       "active": 0, "external_property_id": "cx-ut-conserje",
		                       "webhook_secret": "ut-hook"}).insert(ignore_permissions=True).name
		thread = frappe.get_doc({"doctype": "Channel Message Thread", "thread_id": "th-ut-conserje-erase",
		                         "connection": conn, "property": PROP, "provider": "BookingCom", "reservation": res,
		                         "message_count": 1, "last_sender": "guest"}).insert(ignore_permissions=True).name
		frappe.get_doc({"doctype": "Assistant Conversation", "property": PROP, "channel": "whatsapp",
		                "conversation": "+59800000386", "provider": "WhatsApp", "reservation": res,
		                "state": "active"}).insert(ignore_permissions=True)
		# un WhatsApp sin reserva, atado al huésped por su `guest` (HR-384 A1)
		frappe.get_doc({"doctype": "Assistant Conversation", "property": PROP, "channel": "whatsapp",
		                "conversation": "+59800000387", "provider": "WhatsApp", "guest": guest,
		                "state": "active"}).insert(ignore_permissions=True)

		privacy.erase_guest(guest)
		# Kamra ya borró sus WhatsApp en su after_insert: la lista del conserje se juntó antes
		self.assertFalse(frappe.db.exists("Assistant Conversation", {"channel": "whatsapp", "property": PROP}))
		log = frappe.db.get_value("Agent Action Log", {"action_type": "erase_guest", "reference_name": guest})
		key = f"erase:{log}:{PROP}"
		self.assertEqual(self.row(key).status, "Pending")
		outbox.deliver(key)
		(post,) = self.fake.sent("/erase")
		self.assertEqual(post["path"], f"/v1/properties/{PROP_PATH}/erase")
		self.assertTrue(self.verified(post))
		body = post["json"]
		self.assertEqual((body["erase_id"], body["reservations"]), (f"{log}:{PROP}", [res]))
		self.assertCountEqual(body["conversations"], [
			{"channel": "ota", "conversation": thread}, {"channel": "whatsapp", "conversation": "+59800000386"},
			{"channel": "whatsapp", "conversation": "+59800000387"}])
		row = self.row(key)
		self.assertEqual((row.status, row.body), ("Sent", None))

	def test_a_failing_hook_keeps_the_action_log(self):
		settings.ensure(PROP)
		guest, _res = self.stay()
		with patch.object(outbox, "_queue_erase", side_effect=RuntimeError("x")):
			privacy.erase_guest(guest)
		self.assertTrue(frappe.db.exists("Agent Action Log", {"action_type": "erase_guest", "reference_name": guest}))
		self.assertTrue(frappe.db.exists("Error Log", {"method": "Conserje: supresión sin encolar"}))
		self.assertEqual(frappe.db.count(outbox.DT, {"kind": "erase"}), 0)

	def test_a_property_the_conserje_does_not_know_is_nothing_to_erase(self):
		settings.ensure(PROP)
		guest, _res = self.stay()
		privacy.erase_guest(guest)
		log = frappe.db.get_value("Agent Action Log", {"action_type": "erase_guest", "reference_name": guest})
		self.fake.replies = [(404, {"code": "not_found"})]
		outbox.deliver(f"erase:{log}:{PROP}")
		self.assertEqual(self.row(f"erase:{log}:{PROP}").status, "Sent")


class BookingLockTestCase(ConserjeCase):
	def test_booking_needs_the_check_to_go_auto(self):
		name = self.assistant(booking="Auto")  # sin ajustes del conserje: se guarda
		frappe.db.set_value("Messaging Assistant Settings", name, "mode_booking", "Draft")
		settings.ensure(PROP)
		doc = frappe.get_doc("Messaging Assistant Settings", name)
		doc.mode_booking = "Auto"
		self.assertRaises(frappe.ValidationError, doc.save, ignore_permissions=True)
		frappe.db.set_value(outbox.SETTINGS, PROP, "booking_self_service_verified", 1)
		doc = frappe.get_doc("Messaging Assistant Settings", name)
		doc.mode_booking = "Auto"
		doc.save(ignore_permissions=True)
		self.assertEqual(frappe.db.get_value("Messaging Assistant Settings", name, "mode_booking"), "Auto")


class VigiaTestCase(ConserjeCase):
	def check(self) -> dict:
		return conserje_health.check(NOW)

	def test_off_without_the_url_and_red_if_the_assistant_is_on(self):
		self.conf.pop("conserje_base_url")
		self.assertEqual(self.check()["status"], "off")
		self.assistant(enabled=1)
		self.assertEqual(self.check()["status"], "fail")

	def test_red_when_the_conserje_does_not_answer(self):
		self.fake.health = (503, {"ok": False})
		got = self.check()
		self.assertEqual(got["status"], "fail", got)

	def test_red_at_the_spending_cap(self):
		self.assistant(enabled=1)
		self.fake.status = (200, {**STATUS, "spend_month_usd": 100.2, "over_cap": True})
		got = self.check()
		self.assertEqual(got["status"], "fail", got)
		self.assertIn("tope de gasto", got["detail"])

	def test_green_when_all_is_well(self):
		self.assistant(enabled=1)
		got = self.check()
		self.assertEqual(got["status"], "ok", got)
		(status,) = self.fake.sent("/status")
		self.assertTrue(self.verified(status))
		self.assertNotIn(SECRET, json.dumps(got))
		self.assertIn("conserje", vigia.LABELS)
