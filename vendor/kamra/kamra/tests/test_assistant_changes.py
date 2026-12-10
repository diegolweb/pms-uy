"""Changes a connected assistant proposes to a booking (kamra.assistant_changes):
who it is linked to, what Kamra refuses, the holder's one-time link, the
money (charge first, never give back alone, once per payment), the trail and
undo, and what the assistant's key opens.

Runs with `bench run-tests --module kamra.tests.test_assistant_changes`.
"""

import json
from unittest.mock import patch

import frappe
from frappe.utils import add_days, add_to_date, get_datetime, now_datetime, nowdate

from kamra import assistant_changes as changes
from kamra import assistant_conversations as ac
from kamra import payments, public_api
from kamra import service_accounts as sa
from kamra.tests.audit_fixtures import AuditTestCase, make_guest, make_property, make_reservation, make_room, make_room_type

PROP = "UT Assistant Changes"
OTHER = "UT Assistant Changes B"
NUMBER = "59899000398"  # as Meta stores it
E164 = "+" + NUMBER
EMAIL = "titular.ia@example.com"
PAGE = "https://hotel.example/{lang}/reserva/cambio"
LINKS: list[dict] = []
APPLIED: list[dict] = []
CONFIRMED_TO: dict[str, str] = {}  # where the app says each booking's confirmation went


def record_link(body: dict) -> None:
	"""kamra_on_change_link, as kamra_uy registers it (HR-400)."""
	LINKS.append(body)


def record_applied(body: dict) -> None:
	APPLIED.append(body)


def confirmation_went_to(reservation: str, email: str) -> bool:
	"""kamra_holder_email, as kamra_uy answers it (HR-398b)."""
	return CONFIRMED_TO.get(reservation) == email


class AssistantChangesTestCase(AuditTestCase):
	properties = (PROP, OTHER)

	def setUp(self):
		super().setUp()
		frappe.local.lang = "en"
		LINKS.clear()
		APPLIED.clear()
		CONFIRMED_TO.clear()
		make_property(PROP, country="India", free_cancel_days=5, cancellation_fee="First Night")
		make_property(OTHER, country="India")
		code = frappe.generate_hash(length=6).upper()
		self.rt = make_room_type(PROP, "C" + code, base_price=1000, adults_capacity=2)
		self.room = make_room(PROP, self.rt, "C" + code)
		for dt in (ac.SETTINGS, "Payment Gateway Settings"):
			for name in frappe.get_all(dt, {"property": PROP}, pluck="name"):
				frappe.delete_doc(dt, name, ignore_permissions=True, force=True)
		frappe.get_doc({"doctype": "Payment Gateway Settings", "property": PROP, "gateway": "Razorpay",
		                "enabled": 1, "test_mode": 1}).insert(ignore_permissions=True)
		self.settings()
		hooks = {changes.LINK_HOOK: [f"{__name__}.record_link"],
		         changes.APPLIED_HOOK: [f"{__name__}.record_applied"],
		         changes.EMAIL_HOOK: [f"{__name__}.confirmation_went_to"]}
		for target, kw in ((ac, {"_hook_paths": {"side_effect": lambda hook=ac.HOOK: hooks.get(hook, [])}}),
		                   (ac, {"_after_commit": {"side_effect": lambda fn: fn()}}),
		                   (ac, {"_deliver": {"return_value": ("WAMSG-UT", now_datetime())}})):
			for attr, spec in kw.items():
				self._stack.enter_context(patch.object(target, attr, **spec))
		self._stack.enter_context(patch.dict(frappe.conf, {"kamra_change_page_url": PAGE}))
		frappe.get_doc({"doctype": "WhatsApp Message", "property": PROP, "direction": "Inbound",
		                "status": "Received", "message_type": "Text", "from_number": NUMBER}).insert(
			ignore_permissions=True)
		self.guest = make_guest("Lucía", last_name="Inventada", phone=E164, email=EMAIL)
		self.ci, self.co = add_days(nowdate(), 20), add_days(nowdate(), 23)
		self.res = self.booking()

	# --- fixtures ---------------------------------------------------------------

	def settings(self, **over):
		values = {"enabled": 1, "mode_whatsapp": "Auto", "mode_booking": "Auto", "changes_arrival": "Auto",
		          "changes_dates": "Auto", "changes_cancel": "Auto", "change_min_days": 5,
		          "change_link_whatsapp": 1, **over}
		if frappe.db.exists(ac.SETTINGS, {"property": PROP}):
			frappe.db.set_value(ac.SETTINGS, PROP, values)
		else:
			frappe.get_doc({"doctype": ac.SETTINGS, "property": PROP, **values}).insert(ignore_permissions=True)

	def booking(self, ci=None, co=None, guest=None, mail=True, paid=True, **fields) -> str:
		doc = make_reservation(PROP, self.rt, ci or self.ci, co or self.co, guest=guest or self.guest,
		                       room=self.room, **{"source": "Website", **fields})
		if paid:
			frappe.db.set_value("Reservation", doc.name, "advance_paid", doc.amount_after_tax)
		if mail:
			frappe.get_doc({"doctype": "Email Queue", "reference_doctype": "Reservation",
			                "reference_name": doc.name, "sender": "reservas@example.com", "message": "Confirmada",
			                "status": "Sent", "recipients": [{"recipient": EMAIL}]}).insert(ignore_permissions=True)
		return doc.name

	def propose(self, kind, reference="", conversation=E164, **payload):
		return changes.propose_change(PROP, "whatsapp", conversation, kind, json.dumps(payload),
		                              reference=reference)

	def send(self, request):
		return ac.send(PROP, "whatsapp", E164, "Listo, te mandamos el enlace.",
		               idempotency_key=frappe.generate_hash(length=8), change_request=request)

	def linked(self, kind="dates", **payload):
		"""Proposed and sent: the holder's token."""
		out = self.propose(kind, **payload)
		self.assertEqual(out["state"], "proposed", out)
		self.send(out["request"])
		return out["request"], LINKS[-1]["url"].split("#t=", 1)[1]

	def state(self, request):
		return frappe.db.get_value(changes.DT, request, "state")

	def tickets(self):
		return frappe.get_all("Service Ticket", filters={"property": PROP, "subject": ("like", "Refund%")},
		                      fields=["subject", "reservation", "priority"])

	def stay(self, name=None):
		return frappe.db.get_value("Reservation", name or self.res,
		                           ["check_in_date", "check_out_date", "amount_after_tax", "status", "eta",
		                            "cancellation_fee"], as_dict=True)

	def nights(self, name=None):
		return {str(r.stay_date): r.rate for r in frappe.get_doc("Reservation", name or self.res).night_rates}

	def charges(self, name):
		folios = frappe.get_all("Folio", filters={"reservation": name}, pluck="name")
		return frappe.db.count("Folio Charge", {"parent": ("in", folios)}) if folios else 0

	def cancel_with_fee(self, paid=None):
		"""A cancellation inside the hotel's free window that the holder
		confirmed: (request, booking, preview), waiting for the desk."""
		near = self.booking(add_days(nowdate(), 3), add_days(nowdate(), 5), guest=make_guest("Otro"), mail=False)
		if paid is not None:
			frappe.db.set_value("Reservation", near, "advance_paid", paid)
		code, preview = changes._cancel_preview(near)
		self.assertIsNone(code)
		self.assertGreater(preview["fee"], 0)
		doc = frappe.get_doc({"doctype": changes.DT, "property": PROP, "channel": "whatsapp", "conversation": E164,
		                      "reservation": near, "kind": "cancel", "payload": "{}", "state": "proposed",
		                      "preview": json.dumps(preview), "events": "[]"}).insert(ignore_permissions=True)
		changes._send_link(doc, frappe._dict(channel="whatsapp", conversation=E164), "assistant", whatsapp=False)
		token = LINKS[-1]["url"].split("#t=", 1)[1]
		view = public_api.change_view(token)
		self.assertEqual((view["fee"], view["refund"]), (preview["fee"], preview["refund"]))
		# the page sends the total it showed: for a cancellation, the current one
		self.assertEqual(public_api.change_confirm(token, seen_total=preview["current"]["total"]),
		                 {"state": "needs_staff"})
		return doc.name, near, preview


class TestLinkAndRefusals(AssistantChangesTestCase):
	def test_only_the_exact_number_of_one_active_booking_links(self):
		facts = ac._conversation(PROP, "whatsapp", E164)
		self.assertEqual(changes.link(facts), (1, self.res, None))
		# a number like it but not it (stored as typed): nothing
		frappe.db.set_value("Guest", self.guest, "phone", "099000398")
		self.assertEqual(changes.link(facts), (0, None, "not_linked"))
		self.assertEqual(self.propose("arrival", eta="23:00"),
		                 {"request": None, "state": "refused", "code": "not_linked", "preview": None})
		frappe.db.set_value("Guest", self.guest, "phone", E164)
		self.booking(add_days(nowdate(), 40), add_days(nowdate(), 42))
		self.assertEqual(changes.link(facts), (0, None, "several_reservations"))
		self.assertEqual(self.propose("dates", check_in=self.ci, check_out=add_days(self.co, 1))["code"],
		                 "several_reservations")
		with self.assertRaises(frappe.PermissionError):  # another hotel's conversation
			changes.propose_change(OTHER, "whatsapp", E164, "arrival", json.dumps({"eta": "23:00"}))

	def test_a_reference_always_gets_the_same_answer_and_only_the_desk_sees_the_result(self):
		ota = self.booking(add_days(nowdate(), 60), add_days(nowdate(), 62), guest=make_guest("Otro"),
		                   source="OTA", mail=False)
		frappe.db.set_value("Guest", self.guest, "phone", "099000398")  # this number links to nothing
		answers = {ref: self.propose("dates", reference=ref, check_in=self.ci, check_out=add_days(self.co, 1))
		           for ref in (self.res, "RES-NO-EXISTE", ota)}
		for ref, out in answers.items():
			self.assertEqual((out["state"], out["code"], out["preview"]), ("proposed", "reference_checked", None), ref)
			self.assertTrue(out["request"])
		self.assertEqual([self.send(out["request"])["change"] for out in answers.values()],
		                 [{"state": "proposed", "code": "reference_checked"}] * 3)
		# only the qualifying booking's email gets the link, never by WhatsApp
		self.assertEqual([(b["reservation"], b["whatsapp"]) for b in LINKS], [(self.res, False)])
		bells = frappe.get_all("Kamra Notification", filters={"property": PROP, "subject": ("like", "A guest gave%")},
		                       pluck="subject")
		self.assertEqual(len(bells), 3)
		self.assertTrue(any("nothing was sent (ota)" in b for b in bells), bells)

	def test_kamra_refuses_with_its_code(self):
		later = add_days(self.co, 1)
		cases = []
		ota = self.booking(add_days(nowdate(), 60), add_days(nowdate(), 62), guest=make_guest("Otro"), source="OTA")
		cases.append(("ota", ota))
		cases.append(("not_web", self.booking(add_days(nowdate(), 70), add_days(nowdate(), 72),
		                                      guest=make_guest("Otro"), source="Phone")))
		cases.append(("special_price", self.booking(add_days(nowdate(), 80), add_days(nowdate(), 82),
		                                            guest=make_guest("Otro"), auto_price=0,
		                                            # priced by hand as a whole: the desk types the amount
		                                            amount_before_tax=2000, amount_after_tax=2000)))
		for code, res in cases:
			c, _p = changes._dates_preview(res, str(frappe.db.get_value("Reservation", res, "check_in_date")),
			                               add_days(frappe.db.get_value("Reservation", res, "check_out_date"), 1), 5)
			self.assertEqual(c, code)
		# inside change_min_days, before or after the move
		self.assertEqual(self.propose("dates", check_in=add_days(nowdate(), 3), check_out=add_days(nowdate(), 6))["code"],
		                 "inside_window")
		self.settings(change_min_days=25)
		self.assertEqual(self.propose("dates", check_in=self.ci, check_out=later)["code"], "inside_window")
		self.settings(change_min_days=5)
		self.assertEqual(self.propose("dates", check_in=self.ci, check_out=self.co)["code"], "same_dates")
		# the new night is sold
		self.booking(self.co, later, guest=make_guest("Otro"), mail=False)
		self.assertEqual(self.propose("dates", check_in=self.ci, check_out=later)["code"], "unavailable")
		self.settings(changes_dates="Off")
		self.assertEqual(self.propose("dates", check_in=self.ci, check_out=add_days(self.co, 2))["code"], "mode_off")
		self.settings(changes_dates="Draft")
		frappe.db.set_value("Reservation", self.res, "status", "Pending Payment")
		self.assertEqual(self.propose("dates", check_in=self.ci, check_out=add_days(self.co, 2))["code"], "status")
		frappe.db.set_value("Reservation", self.res, "status", "Confirmed")
		frappe.db.delete("Email Queue", {"reference_name": self.res})
		self.assertEqual(self.propose("cancel")["code"], "no_confirmation_email")

	def test_three_links_a_day_per_booking(self):
		self.settings(change_min_days=0)
		for i in range(3):
			self.linked(check_in=self.ci, check_out=add_days(self.co, -1 - (i % 2)))
		self.assertEqual(self.propose("dates", check_in=self.ci, check_out=add_days(self.co, -1))["code"], "limit")


class TestHolderLink(AssistantChangesTestCase):
	def test_the_assistant_never_sees_contact_token_or_link(self):
		out = self.propose("dates", check_in=self.ci, check_out=add_days(self.co, 1))
		sent = self.send(out["request"])
		context = ac.context(PROP, "whatsapp", E164)
		self.assertEqual(context["conversation"]["changes"],
		                 {"arrival": "auto", "dates": "auto", "cancel": "auto", "link_level": 1})
		token = LINKS[-1]["url"].split("#t=", 1)[1]
		self.assertTrue(LINKS[-1]["url"].startswith("https://hotel.example/es/reserva/cambio#t="))
		self.assertTrue(LINKS[-1]["whatsapp"])
		seen = json.dumps([out, sent, context], default=str)
		for secret in (EMAIL, NUMBER[3:], token, "hotel.example"):
			self.assertNotIn(secret, seen)
		row = frappe.get_doc(changes.DT, out["request"])
		self.assertNotIn(token, json.dumps(row.as_dict(), default=str))
		self.assertEqual(row.token_hash, changes._hash(token))

	def test_one_use_24_hours_void_if_the_booking_changed_and_a_get_never_confirms(self):
		request, token = self.linked(check_in=add_days(self.ci, 1), check_out=add_days(self.co, 1))
		view = public_api.change_view(token)
		self.assertEqual((view["kind"], view["reference"], view["first_name"], view["state"]),
		                 ("dates", self.res, "Lucía", "awaiting_holder"))
		self.assertEqual(self.state(request), "awaiting_holder")  # the GET changed nothing
		self.assertEqual(public_api.change_view("x" * 43), {"code": "invalid"})
		self.assertEqual(frappe.local.response.pop("http_status_code"), 403)
		# a total other than the one shown: shown again, nothing happens
		wrong = public_api.change_confirm(token, seen_total=view["new"]["total"] + 50)
		self.assertEqual((wrong["state"], wrong["code"]), ("awaiting_holder", "price_changed"))
		self.assertEqual(str(self.stay().check_in_date), self.ci)
		out = public_api.change_confirm(token, seen_total=view["new"]["total"])
		self.assertIn(out["state"], ("applied", "awaiting_payment", "needs_staff"))
		self.assertEqual(public_api.change_confirm(token, seen_total=view["new"]["total"]), {"code": "used"})
		self.assertEqual(frappe.local.response.pop("http_status_code"), 403)
		# 24 hours
		_r2, late = self.linked(check_in=add_days(self.ci, 2), check_out=add_days(self.co, 2))
		frappe.db.set_value(changes.DT, _r2, "expires_at", add_to_date(now_datetime(), minutes=-1))
		self.assertEqual(public_api.change_confirm(late, seen_total=0), {"code": "expired"})
		frappe.local.response.pop("http_status_code", None)
		# the booking changed after the link went out
		_r3, stale = self.linked(check_in=add_days(self.ci, 3), check_out=add_days(self.co, 3))
		doc = frappe.get_doc("Reservation", self.res)
		doc.special_requests = "Cuna"
		doc.save(ignore_permissions=True)
		self.assertEqual(public_api.change_confirm(stale, seen_total=0), {"code": "stale"})
		frappe.local.response.pop("http_status_code", None)

	def test_the_page_reads_the_link_by_post_only(self):
		# a token in a GET's query would land in the web server's access log
		self.assertEqual(frappe.allowed_http_methods_for_whitelisted_func.get(public_api.change_view), ["POST"])

	def test_the_confirmation_email_outlives_the_mail_queue(self):
		# Frappe clears its mail queue after 30 days: without the app's record, no self-service
		frappe.db.delete("Email Queue", {"reference_doctype": "Reservation", "reference_name": self.res})
		self.assertIsNone(changes.holder_email(self.res))
		self.assertEqual(self.propose("cancel")["code"], "no_confirmation_email")
		# the app that sent the confirmation keeps where it went, for good
		CONFIRMED_TO[self.res] = EMAIL
		self.assertEqual(changes.holder_email(self.res), EMAIL)
		self.assertEqual(self.propose("cancel")["state"], "proposed")
		frappe.db.set_value("Guest", self.guest, "email", "otro-ut@example.com")  # not where it went
		self.assertIsNone(changes.holder_email(self.res))

	def test_it_was_not_me_voids_it_and_rings(self):
		request, token = self.linked(kind="cancel")
		self.assertEqual(public_api.change_reject(token), {"state": "rejected"})
		self.assertEqual(self.state(request), "rejected")
		self.assertEqual(self.stay().status, "Confirmed")
		self.assertTrue(frappe.db.exists("Kamra Notification", {"property": PROP, "subject": (
			"like", "The guest says they did not ask%")}))


class TestMoney(AssistantChangesTestCase):
	def test_kept_nights_keep_their_price_and_the_difference_is_charged_first_once(self):
		before = self.nights()
		rt = frappe.get_doc("Room Type", self.rt)
		rt.base_price = 1500
		rt.save(ignore_permissions=True)
		later = add_days(self.co, 1)
		request, token = self.linked(check_in=self.ci, check_out=later)
		view = public_api.change_view(token)
		with patch.object(payments, "create_payment_link", wraps=payments.create_payment_link) as made:
			out = public_api.change_confirm(token, seen_total=view["new"]["total"])
		self.assertEqual(out["state"], "awaiting_payment")
		self.assertTrue(out["payment_url"])
		row = frappe.get_doc(changes.DT, request)
		# the link stops charging when the request expires (2 hours)
		self.assertEqual(get_datetime(made.call_args.kwargs["expires_at"]), get_datetime(row.expires_at))
		self.assertLessEqual(get_datetime(row.expires_at), add_to_date(now_datetime(), hours=changes.PAYMENT_HOURS))
		folio = frappe.db.get_value("Folio", {"reservation": self.res, "folio_type": "Guest"},
		                            ["name", "payment_link_id", "payment_link_amount"], as_dict=True)
		self.assertEqual(folio.payment_link_id, row.payment_link_id)
		self.assertAlmostEqual(folio.payment_link_amount, view["difference"], places=2)
		self.assertAlmostEqual(row.amount_due, view["difference"], places=2)
		self.assertGreater(view["difference"], 0)
		self.assertEqual(str(self.stay().check_out_date), self.co)  # not before it is paid
		self.assertTrue(payments.settle_payment_link(folio.name, row.payment_link_id, row.amount_due,
		                                             reference="pay-ut-1"))
		self.assertEqual(self.state(request), "applied")
		stay = self.stay()
		self.assertEqual(str(stay.check_out_date), later)
		self.assertAlmostEqual(stay.amount_after_tax, view["new"]["total"], places=2)
		nights = self.nights()
		for night, rate in before.items():  # booked nights at their booked rate
			self.assertEqual(nights[night], rate, night)
		self.assertGreater(nights[self.co], before[self.ci])  # the new night at today's price
		self.assertEqual([b["request"] for b in APPLIED], [request])
		# the same payment again: nothing; another payment on the link: a refund task, not a second change
		self.assertFalse(payments.settle_payment_link(folio.name, row.payment_link_id, row.amount_due,
		                                              reference="pay-ut-1"))
		self.assertTrue(payments.settle_payment_link(folio.name, row.payment_link_id, row.amount_due,
		                                             reference="pay-ut-2"))
		self.assertEqual(len(APPLIED), 1)
		self.assertEqual(len(self.tickets()), 1)
		self.assertEqual(str(self.stay().check_out_date), later)

	def test_moving_the_dates_keeps_the_shared_nights(self):
		before = self.nights()
		rt = frappe.get_doc("Room Type", self.rt)
		rt.base_price = 1500
		rt.save(ignore_permissions=True)
		ci, co = add_days(self.ci, 1), add_days(self.co, 1)
		_c, preview = changes._dates_preview(self.res, ci, co, 5)
		doc = frappe.get_doc("Reservation", self.res)
		doc.flags.keep_booked_nights = True
		from kamra.api import _amend_dates
		_amend_dates(doc, ci, co, confirm_price=1)
		nights = self.nights()
		self.assertEqual([nights[d] for d in (add_days(self.ci, 1), add_days(self.ci, 2))],
		                 [before[add_days(self.ci, 1)], before[add_days(self.ci, 2)]])
		self.assertGreater(nights[self.co], before[self.ci])
		self.assertAlmostEqual(self.stay().amount_after_tax, preview["new"]["total"], places=2)

	def test_a_room_taken_during_the_payment_fails_and_asks_for_a_refund(self):
		later = add_days(self.co, 1)
		request, token = self.linked(check_in=self.ci, check_out=later)
		view = public_api.change_view(token)
		self.assertEqual(public_api.change_confirm(token, seen_total=view["new"]["total"])["state"],
		                 "awaiting_payment")
		self.booking(self.co, later, guest=make_guest("Otro"), mail=False)
		row = frappe.get_doc(changes.DT, request)
		folio = frappe.db.get_value("Folio", {"reservation": self.res, "folio_type": "Guest"})
		self.assertTrue(payments.settle_payment_link(folio, row.payment_link_id, row.amount_due, reference="pay-ut-3"))
		self.assertEqual((self.state(request), frappe.db.get_value(changes.DT, request, "code")),
		                 ("failed", "unavailable"))
		self.assertEqual(str(self.stay().check_out_date), self.co)
		self.assertEqual([t.priority for t in self.tickets()], ["Urgent"])

	def test_a_stay_leaves_its_room_when_the_type_has_another(self):
		"""The room is sold on the new night; the type has a free one."""
		later = add_days(self.co, 1)
		self.booking(self.co, later, guest=make_guest("Otro"), mail=False)
		self.assertEqual(self.propose("dates", check_in=self.ci, check_out=later)["code"], "unavailable")
		make_room(PROP, self.rt, "D" + frappe.generate_hash(length=6).upper())
		code, preview = changes._dates_preview(self.res, self.ci, later, 5)
		self.assertIsNone(code)
		row = frappe.get_doc({"doctype": changes.DT, "name": "UT-change", "reservation": self.res,
		                      "payload": json.dumps({"check_in": self.ci, "check_out": later}),
		                      "preview": json.dumps(preview)})
		self.assertIsNone(changes._apply_dates(row, "UT"))
		self.assertEqual(str(self.stay().check_out_date), later)
		self.assertIsNone(frappe.db.get_value("Reservation", self.res, "room"))

	def test_money_back_and_a_cancellation_fee_wait_for_a_person(self):
		request, token = self.linked(check_in=self.ci, check_out=add_days(self.co, -1))
		view = public_api.change_view(token)
		self.assertLess(view["difference"], 0)
		self.assertEqual(public_api.change_confirm(token, seen_total=view["new"]["total"]), {"state": "needs_staff"})
		self.assertAlmostEqual(frappe.db.get_value(changes.DT, request, "refund_due"), -view["difference"], places=2)
		self.assertEqual(str(self.stay().check_out_date), self.co)
		self.assertEqual(self.tickets(), [])
		self.assertAlmostEqual(frappe.db.get_value("Reservation", self.res, "advance_paid"),
		                       self.stay().amount_after_tax, places=2)  # nothing given back
		# a cancellation inside the hotel's free window
		near = self.booking(add_days(nowdate(), 3), add_days(nowdate(), 5), guest=make_guest("Otro"), mail=False)
		code, preview = changes._cancel_preview(near)
		self.assertIsNone(code)
		self.assertGreater(preview["fee"], 0)
		doc = frappe.get_doc({"doctype": changes.DT, "property": PROP, "channel": "whatsapp", "conversation": E164,
		                      "reservation": near, "kind": "cancel", "payload": "{}", "state": "proposed",
		                      "preview": json.dumps(preview), "events": "[]"}).insert(ignore_permissions=True)
		changes._send_link(doc, frappe._dict(channel="whatsapp", conversation=E164), "assistant", whatsapp=False)
		token = LINKS[-1]["url"].split("#t=", 1)[1]
		self.assertIsNone(preview["new"])
		# the page sends the total it showed: for a cancellation, the current one
		self.assertEqual(public_api.change_confirm(token, seen_total=preview["current"]["total"]),
		                 {"state": "needs_staff"})
		self.assertEqual(self.stay(near).status, "Confirmed")

	def test_approving_a_cancellation_the_booking_left_meanwhile_charges_nothing(self):
		from kamra.api import _do_cancel
		request, near, _preview = self.cancel_with_fee()
		_do_cancel(frappe.get_doc("Reservation", near), note="by hand, meanwhile")
		before = (self.charges(near), self.stay(near).cancellation_fee, self.tickets())
		with self.assertRaises(changes.ChangeConflict):
			changes.approve_change(request)
		self.assertEqual((self.charges(near), self.stay(near).cancellation_fee, self.tickets()), before)
		self.assertEqual(frappe.db.get_value(changes.DT, request, ["state", "code"]), ("failed", "status"))
		# a fee other than the one the holder confirmed: nothing either
		request, near, preview = self.cancel_with_fee()
		frappe.db.set_value(changes.DT, request, "preview", json.dumps({**preview, "fee": preview["fee"] + 1}))
		charges = self.charges(near)
		with self.assertRaises(changes.ChangeConflict):
			changes.approve_change(request)
		self.assertEqual((self.stay(near).status, self.charges(near)), ("Confirmed", charges))
		self.assertEqual(frappe.db.get_value(changes.DT, request, ["state", "code"]), ("failed", "price_changed"))
		self.assertEqual(self.tickets(), before[2])

	def test_the_holder_sees_the_fee_and_what_really_goes_back(self):
		# not paid: nothing goes back, whatever the total
		unpaid = self.booking(add_days(nowdate(), 30), add_days(nowdate(), 32), guest=make_guest("Sin pago"),
		                      mail=False, paid=False)
		_code, preview = changes._cancel_preview(unpaid)
		self.assertEqual((preview["fee"], preview["refund"]), (0.0, 0.0))
		self.assertLess(preview["difference"], 0)
		# a deposit below the fee: nothing back; the desk applies it and nothing is refunded
		request, _near, preview = self.cancel_with_fee(paid=90)
		self.assertEqual(preview["refund"], 0.0)
		self.assertEqual(frappe.db.get_value(changes.DT, request, "refund_due"), 0.0)
		self.assertEqual(changes.approve_change(request)["state"], "applied")
		self.assertEqual(self.tickets(), [])
		# more paid than the fee: what is left goes back, the same figure shown, kept and refunded
		request, _near, preview = self.cancel_with_fee(paid=2000)
		self.assertAlmostEqual(preview["refund"], 2000 - preview["fee"], places=2)
		self.assertGreater(preview["refund"], 0)
		self.assertAlmostEqual(frappe.db.get_value(changes.DT, request, "refund_due"), preview["refund"], places=2)
		self.assertAlmostEqual(changes.approve_change(request)["fee"], preview["fee"], places=2)
		self.assertAlmostEqual(frappe.db.get_value(changes.DT, request, "refund_due"), preview["refund"], places=2)
		[ticket] = self.tickets()
		self.assertIn(changes._money(PROP, preview["refund"]), ticket.subject)
		# cheaper dates with only a deposit paid: the total goes down, nothing goes back
		total = self.stay().amount_after_tax
		frappe.db.set_value("Reservation", self.res, "advance_paid", round(total / 3, 2))
		request, token = self.linked(check_in=self.ci, check_out=add_days(self.co, -1))
		view = public_api.change_view(token)
		self.assertLess(view["difference"], 0)
		self.assertEqual((view["fee"], view["refund"]), (0.0, 0.0))
		self.assertEqual(public_api.change_confirm(token, seen_total=view["new"]["total"]), {"state": "needs_staff"})
		self.assertEqual(frappe.db.get_value(changes.DT, request, "refund_due"), 0.0)

	def test_a_free_cancellation_is_applied_with_no_fee_and_a_refund_task(self):
		request, token = self.linked(kind="cancel")
		view = public_api.change_view(token)
		total = self.stay().amount_after_tax
		self.assertEqual((view["new"], view["current"]["total"], view["difference"]), (None, total, -total))
		self.assertEqual(public_api.change_confirm(token, seen_total=total), {"state": "applied"})
		stay = self.stay()
		self.assertEqual((stay.status, stay.cancellation_fee), ("Cancelled", 0))
		self.assertEqual([t.reservation for t in self.tickets()], [self.res])
		self.assertEqual(LINKS[-1]["whatsapp"], False)  # cancelling: email only


class TestTrailAndDesk(AssistantChangesTestCase):
	def test_arrival_applies_with_the_reply_and_undo_puts_the_snapshot_back(self):
		out = self.propose("arrival", eta="23:30")
		self.assertIsNone(out["preview"])
		self.assertEqual(self.send(out["request"])["change"], {"state": "applied"})
		self.assertEqual(self.stay().eta, "23:30")
		self.assertEqual(changes.undo_change(out["request"]), {"state": "undone"})
		self.assertFalse(self.stay().eta)
		events = [e["what"] for e in json.loads(frappe.db.get_value(changes.DT, out["request"], "events"))]
		self.assertEqual(events, ["proposed", "applied: ETA 23:30", "undone"])
		self.assertTrue(frappe.db.exists("Agent Action Log", {"action_type": "assistant_change",
		                                                      "reference_name": self.res}))

	def test_undo_of_new_dates_restores_dates_rates_and_total(self):
		before, total = self.nights(), self.stay().amount_after_tax
		rt = frappe.get_doc("Room Type", self.rt)
		rt.base_price = 1500
		rt.save(ignore_permissions=True)
		request, token = self.linked(check_in=add_days(self.ci, 1), check_out=add_days(self.co, 1))
		view = public_api.change_view(token)
		out = public_api.change_confirm(token, seen_total=view["new"]["total"])
		row = frappe.get_doc(changes.DT, request)
		folio = frappe.db.get_value("Folio", {"reservation": self.res, "folio_type": "Guest"})
		self.assertEqual(out["state"], "awaiting_payment")
		payments.settle_payment_link(folio, row.payment_link_id, row.amount_due, reference="pay-ut-4")
		self.assertEqual(self.state(request), "applied")
		changes.undo_change(request)
		stay = self.stay()
		self.assertEqual((str(stay.check_in_date), str(stay.check_out_date)), (self.ci, self.co))
		self.assertEqual(self.nights(), before)
		self.assertAlmostEqual(stay.amount_after_tax, total, places=2)
		self.assertEqual(len(self.tickets()), 1)  # what was paid for the change goes back by a person

	def test_a_draft_runs_its_change_when_the_desk_sends_it_and_discarding_rejects_it(self):
		self.settings(changes_arrival="Draft")
		out = self.propose("note", text="Llegan con un perro chico.")
		with self.assertRaises(ac.AssistantConflict):  # Auto send of a Draft change
			self.send(out["request"])
		draft = ac.suggest(PROP, "whatsapp", E164, "Anotado.", change_request=out["request"])["draft_id"]
		sent = ac.send_draft(PROP, "whatsapp", E164, draft, "Anotado.")
		self.assertEqual(sent["change"], {"state": "applied"})
		self.assertIn("] Llegan con un perro chico.", frappe.db.get_value("Reservation", self.res, "special_requests"))
		other = self.propose("arrival", eta="20:00")
		draft = ac.suggest(PROP, "whatsapp", E164, "Anotado.", change_request=other["request"])["draft_id"]
		ac.discard_draft(PROP, "whatsapp", E164, draft)
		self.assertEqual(self.state(other["request"]), "rejected")

	def test_a_draft_whose_change_expired_does_not_go_out(self):
		self.settings(changes_dates="Draft")
		out = self.propose("dates", check_in=add_days(self.ci, 1), check_out=add_days(self.co, 1))
		draft = ac.suggest(PROP, "whatsapp", E164, "Te mandamos el enlace.", change_request=out["request"])["draft_id"]
		frappe.db.set_value(changes.DT, out["request"], "creation", add_to_date(now_datetime(), hours=-25))
		with self.assertRaises(changes.ChangeExpired):  # past 24 hours, before the clock got to it
			ac.send_draft(PROP, "whatsapp", E164, draft, "Te mandamos el enlace.")
		self.assertEqual(self.state(out["request"]), "expired")  # what the tray reads after the 409
		with self.assertRaises(changes.ChangeExpired):
			ac.send_draft(PROP, "whatsapp", E164, draft, "Te mandamos el enlace.")
		self.assertEqual((LINKS, ac._deliver.call_count), ([], 0))
		# the desk may still send the text without it
		sent = ac.send_draft(PROP, "whatsapp", E164, draft, "Te escribimos en un rato.", drop_change=1)
		self.assertNotIn("change", sent)

	def test_expired_links_and_payments_leave_the_booking_alone(self):
		request, _token = self.linked(check_in=self.ci, check_out=add_days(self.co, 1))
		frappe.db.set_value(changes.DT, request, "expires_at", add_to_date(now_datetime(), minutes=-1))
		changes.expire_changes()
		self.assertEqual(self.state(request), "expired")
		self.assertEqual(str(self.stay().check_out_date), self.co)

	def test_the_changes_scope_opens_propose_change_and_nothing_else(self):
		self.assertFalse(sa.scope_roles(["guest.changes"]) & {"Hotel Admin", "System Manager", "Administrator"})
		acct = sa.create_service_account("TEST conserje cambios " + frappe.generate_hash(length=6),
		                                 ["guest.changes"], [PROP])
		frappe.local.cache.pop("kamra_service_accounts", None)
		frappe.set_user(acct["user"])  # nosemgrep: frappe-setuser -- the caller under test
		try:
			account = sa.account_for()
			self.assertIsNone(sa.refusal(account, "/api/method/kamra.assistant_changes.propose_change"))
			for path in ("assistant_changes.approve_change", "assistant_changes.undo_change",
			             "assistant_changes.change_detail", "public_api.change_confirm",
			             "assistant_conversations.send_draft", "api.amend_stay", "api.cancel_reservation",
			             "payments.settle_payment_link"):
				self.assertTrue(sa.refusal(account, f"/api/method/kamra.{path}"), path)
		finally:
			frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- test fixture
			frappe.local.cache.pop("kamra_service_accounts", None)
