"""Payment Links for folio settlement.

Lightweight by design: one REST call out, one webhook in. Which gateways a
property may use is its country pack's call (India: Razorpay, Cashfree);
this module decides what a link is for and posts the money, and never
speaks a gateway's API itself.
"""

import frappe
from frappe.utils import now_datetime

from kamra.authz import require_perm, require_roles
from kamra.lost_race import LOST, if_lost, job_goes_again
from kamra.over_paid import bell_if_over
from kamra.panel_language import kept_lang, kept_language

RECORD = "Payment Link Record"
# a stay change's link (kamra.assistant_changes) is only the difference of
# the new dates: another payment never makes it paid twice, and annulling
# it would expire the guest's change (on_link_annulled)
STAY_CHANGE = "Stay change"


class LinkAlreadyPaid(frappe.ValidationError):
	"""The gateway says a link the desk wants to annul was already paid. A
	country provider raises it from cancel_link (with its own words) so a new
	link is never sent over a paid one."""


def _settings(property: str):
	name = frappe.db.get_value(
		"Payment Gateway Settings", {"property": property, "enabled": 1})
	if not name:
		frappe.throw(frappe._("No payment gateway configured for this property. "
		                      "Add API keys under Payment Gateway Settings."))
	return frappe.get_doc("Payment Gateway Settings", name)


def create_payment_link(folio_name: str, amount: float | None = None,
                        purpose: str = "Stay bill",
                        return_url: str | None = None, expires_at=None,
                        guest_page: bool = False, keep_hold: bool = False) -> dict:
	"""A link for the folio's balance - or, before arrival, for an explicit
	amount (a booking deposit), when the folio has no charges yet.
	`return_url` is where the gateway sends the guest after paying, and
	`expires_at` (a naive datetime in the system time zone) when the link
	stops charging, for gateways that take them (see
	localization.create_gateway_link); without it, link_end. `keep_hold` is for
	a link the guest asks for on a page of their own: the booking's hold goes on
	as it was. Without it the hold waits until the new link is sent (link_sent).
	`guest_page` (the desk's buttons and the website's booking deposit)
	sends the guest to the hotel's own payment page where the gateway's
	provider offers one; test mode keeps its fake link."""
	from kamra import localization as loc

	folio = frappe.get_doc("Folio", folio_name)
	if folio.status == "Closed":
		frappe.throw(frappe._("Folio is closed."))
	amount = float(amount) if amount else (
		most_a_link_may_charge(folio) if in_house_bill(folio) else left_to_ask(folio))
	if not amount or amount <= 0:
		frappe.throw(frappe._("Nothing due on this folio."))
	pack = loc.pack_for(folio.property)
	if not loc.payment_gateways(pack):
		frappe.throw(frappe._("Online payment links are not available for this property's country."))
	settings = _settings(folio.property)
	guest = frappe.get_doc("Guest", folio.guest)
	currency = frappe.get_cached_value("Property", folio.property,
	                                   "currency") or loc.default_currency(pack)

	# one live link per folio: the open one goes before a new one is asked
	# for; if the gateway says it was paid meanwhile, nothing new is sent
	# unless that payment is already on the folio (the balance counts it)
	sent_at = None
	for prev, sent in frappe.get_all(RECORD, filters={"folio": folio.name, "state": "Open"},
	                                 fields=["link_id", "sent_at"], as_list=True):
		sent_at = sent_at or (sent if keep_hold else None)
		try:
			annul_link(prev, state="Replaced", keep_hold=keep_hold)
		except LinkAlreadyPaid:
			if _payment_on_folio(folio, pack, settings, prev):
				frappe.clear_last_message()  # the refusal of the annul: not this request's answer
				continue
			frappe.throw(frappe._("The previous link was already paid: check the folio "
			                      "before sending another."), exc=LinkAlreadyPaid)

	expires_at = expires_at or link_end(folio.property)
	if settings.test_mode:
		# local demo: fake link, settle via the webhook simulator
		link_id = f"plink_TEST{frappe.generate_hash(length=10)}"
		url = loc.test_gateway_link(pack, settings.gateway, link_id)
	else:
		link_id, url = loc.create_gateway_link(
			pack, settings,
			return_url=return_url,
			expires_at=expires_at,
			guest_page=guest_page,
			amount=amount,
			currency=currency.upper(),
			reference=folio.name,
			description=f"{purpose} {folio.name} · {folio.guest_name}",
			customer={"name": guest.full_name, "contact": guest.phone or "",
			          "email": guest.email or ""},
			notes={"folio": folio.name, "property": folio.property},
		)

	from kamra.savings import log_action
	try:
		folio.db_set("payment_link_id", link_id, update_modified=False)
		folio.db_set("payment_link_url", url, update_modified=False)
		folio.db_set("payment_link_amount", amount, update_modified=False)
		_record_open(folio, link_id, url, amount, currency, purpose, expires_at, sent_at)
		log_action("send_payment_link", "Folio", folio.name, folio.property,
		           minutes_saved=4,
		           rationale=f"{purpose} link {currency} {amount:,.0f} for {guest.full_name}",
		           channel="API")
	except LOST:
		# no record of the link is left, or will be once this is undone, and nobody has seen it
		if not settings.test_mode:
			_cancel_unseen_link(pack, settings, link_id)
		raise
	return {"url": url, "link_id": link_id, "amount": amount,
	        "currency": currency, "test_mode": bool(settings.test_mode)}


def _cancel_unseen_link(pack, settings, link_id: str) -> None:
	"""Ask the gateway to stop charging a link nobody was given. One that cannot
	or does not answer keeps it until it expires."""
	from kamra import localization as loc
	try:
		loc.cancel_gateway_link(pack, settings, link_id)
	except Exception:
		frappe.clear_last_message()


def in_house_bill(folio) -> bool:
	"""The own bill of a guest in house: its nights come one by one, so what is
	left to pay is what they will owe at check-out, not today's balance."""
	return bool(folio.reservation and (folio.folio_type or "Guest") == "Guest" and frappe.db.get_value(
		"Reservation", folio.reservation, "status") == "Checked In")


def left_to_ask(folio) -> float:
	"""The balance of any other bill, less, of a group's room that left, what the group's money outside Kamra's bills pays
	of it (channel_payments.paid_outside_now): its page said 4 left and its link asked 44 (110B)."""
	due = float(folio.balance or 0)
	if due <= 0 or not folio.reservation or (folio.folio_type or "Guest") != "Guest":
		return due
	from kamra.channel_payments import paid_outside_now
	res = frappe.db.get_value("Reservation", folio.reservation, [
		"name", "status", "ota_collect", "group_booking", "property"], as_dict=True)
	got = paid_outside_now(res) if res and res.status == "Checked Out" else None
	return min(due, got["left"]) if got else due


def link_end(property: str):
	"""When a link the hotel sends now stops charging: desk_hold_minutes from
	now, the same a desk booking waits for it. None (0 there): the gateway's
	own expiry."""
	from frappe.utils import add_to_date, cint

	from kamra.settings import get_setting
	minutes = cint(get_setting(property, "desk_hold_minutes"))
	return add_to_date(now_datetime(), minutes=minutes) if minutes else None


def link_sent(link_id: str) -> None:
	"""The hotel sends the guest a link now (emailed, or copied to send it): its
	time, and that of a booking waiting for its payment, count from here. Only
	the first time: sending the same link again gives no more time."""
	from frappe.utils import add_to_date, get_datetime

	row = frappe.db.get_value(RECORD, {"link_id": link_id}, [
		"name", "state", "sent_at", "creation", "expires_at", "property", "reservation"],
		as_dict=True, for_update=True)
	if not row or row.state != "Open" or row.sent_at:
		return
	now = now_datetime()
	if row.expires_at and get_datetime(row.expires_at) <= now:
		frappe.throw(frappe._("This payment link has expired: create a new one."))
	values = {"sent_at": now}
	end = link_end(row.property)
	# one just made already ends when it should
	if end and get_datetime(row.creation) < add_to_date(now, minutes=-1) and _extend(row, link_id, end):
		values["expires_at"] = end
	frappe.db.set_value(RECORD, row.name, values, update_modified=False)
	if row.reservation and frappe.db.get_value("Reservation", row.reservation, "status") in (
			"Pending Payment", "Held"):
		from kamra.api import _desk_hold_minutes
		from kamra.reservation_state import hold_expiry
		frappe.db.set_value("Reservation", row.reservation, {
			"hold_expires_on": hold_expiry(_desk_hold_minutes(row.property)), "link_reminder_on": None,
		}, update_modified=False)


def _extend(row, link_id: str, end) -> bool:
	"""Ask the gateway to keep charging a link until `end`. One that cannot, or
	does not answer, keeps the link's own end; the booking's hold is ours."""
	from kamra import localization as loc

	try:
		settings = _settings(row.property)
		if settings.test_mode:
			return True
		return loc.extend_gateway_link(loc.pack_for(row.property), settings, link_id, end)
	except Exception as error:
		frappe.clear_last_message()
		frappe.log_error(title="Payment link not extended when sent", message=type(error).__name__,
		                 reference_doctype=RECORD, reference_name=row.name)
		return False


def _wait_for_a_new_link(row) -> None:
	"""A link the hotel had sent can no longer be paid: a booking waiting for
	that payment is not released until the hotel sends another."""
	from kamra.link_watch import first_reminder

	if row.sent_at and row.reservation and frappe.db.get_value(
			"Reservation", row.reservation, "status") in ("Pending Payment", "Held"):
		frappe.db.set_value("Reservation", row.reservation, {
			"hold_expires_on": None, "link_reminder_on": first_reminder()}, update_modified=False)


def _payment_on_folio(folio, pack, settings, link_id: str) -> bool:
	"""Whether the payment a paid link was paid with is already posted on its
	folio. The gateway names it as its own event did (settle_payment_link
	keeps that reference). A gateway that cannot say or does not answer is a
	no: the money may still be on its way."""
	from kamra import localization as loc

	try:
		reference = (loc.gateway_link_status(pack, settings, link_id) or {}).get("reference")
	except Exception:
		frappe.clear_last_message()
		return False
	return bool(reference) and any(p.reference == reference for p in folio.payments)


def _record_open(folio, link_id: str, url: str, amount: float, currency: str,
                 purpose: str, expires_at=None, sent_at=None) -> None:
	"""The record of a link just made: Open. A gateway never gives the same id
	twice; if one did, its record is reopened rather than duplicated."""
	values = {"folio": folio.name, "reservation": folio.reservation,
	          "property": folio.property, "amount": amount, "currency": currency,
	          "purpose": purpose, "url": url, "state": "Open", "annulled_by": None,
	          "annulled_at": None, "late_payment": 0, "expires_at": expires_at,
	          "sent_at": sent_at, "lapse_told": 0}
	name = frappe.db.get_value(RECORD, {"link_id": link_id}, "name")
	if name:
		frappe.db.set_value(RECORD, name, values, update_modified=False)
	else:
		frappe.get_doc({"doctype": RECORD, "link_id": link_id, **values}).insert(
			ignore_permissions=True)


def _paid_per_gateway(name: str) -> None:
	"""The gateway says an Open link was paid: the record is Paid, and stays
	so after the refusal that follows rolls the request back - otherwise a
	link paid before its record existed (the v48 patch could not ask the
	gateway) would refuse every new link on the folio, forever. The money
	itself still comes in by the gateway's own event."""
	def mark():
		if frappe.db.get_value(RECORD, name, "state") == "Open":
			frappe.db.set_value(RECORD, name, "state", "Paid", update_modified=False)

	def mark_and_keep():
		if frappe.flags.kamra_job_goes_again:
			return  # the next go asks the gateway again, and tells the desk (job_goes_again)
		mark()
		frappe.db.commit()  # nosemgrep: frappe-manual-commit -- after the request's rollback

	mark()  # a caller that catches the refusal and goes on keeps it too
	frappe.db.after_rollback.add(mark_and_keep)


def annul_link(link_id: str, state: str = "Annulled", keep_hold: bool = False,
               outdated: bool = False) -> dict:
	"""Take a link out of use: the gateway stops charging it and whoever
	opens it is told it is no longer valid. `state` is Annulled (the desk did
	it) or Replaced (a newer link for the same folio). Already annulled or
	replaced: returned as it is. Paid: refused (LinkAlreadyPaid). A gateway
	that refuses leaves everything as it was. A gateway that cannot annul
	links refuses the desk's annul; a newer link still replaces the old one
	here (the gateway keeps it until it expires, as before). A payment that
	still lands is posted as any other and flagged (settle_payment_link). A
	booking held for a link that had been sent waits for the next one, with no
	end (_wait_for_a_new_link), unless `keep_hold`. `outdated`: the booking's
	total changed and the link asked for the one before."""
	from kamra import localization as loc

	name = frappe.db.get_value(RECORD, {"link_id": link_id}, "name")
	if not name:
		frappe.throw(frappe._("No payment link {0}.").format(link_id))
	row = frappe.get_doc(RECORD, name)
	if row.state in ("Annulled", "Replaced"):
		return row.as_dict()
	if row.state == "Paid":
		frappe.throw(frappe._("This payment link was already paid."), exc=LinkAlreadyPaid)
	settings = _settings(row.property)
	if not settings.test_mode:
		pack = loc.pack_for(row.property)
		if state != "Replaced" or loc.gateway_cancels_links(pack, settings.gateway):
			try:
				loc.cancel_gateway_link(pack, settings, link_id)
			except LinkAlreadyPaid:
				_paid_per_gateway(row.name)
				raise
		# it no longer charges there, whatever comes of this request here
		if_lost("kamra.payments.keep_annulled", name=name, state=state, keep_hold=keep_hold, outdated=outdated,
		        by=frappe.session.user)
	_annulled(row, state, keep_hold, outdated, frappe.session.user)
	return row.as_dict()


@job_goes_again
def keep_annulled(name: str, state: str, keep_hold: bool, outdated: bool, by: str) -> None:
	"""A link the gateway no longer charges is not Open here either, though what annulled it was lost (if_lost)."""
	_annulled(frappe.get_doc(RECORD, name), state, keep_hold, outdated, by)


def _annulled(row, state: str, keep_hold: bool, outdated: bool, user: str) -> None:
	link_id = row.link_id
	if row.state != "Open":
		return
	row.db_set({"state": state, "annulled_by": user,
	            "annulled_at": now_datetime(), "outdated": int(outdated)}, update_modified=False)
	if frappe.db.get_value("Folio", row.folio, "payment_link_id") == link_id:
		frappe.db.set_value("Folio", row.folio, {
			"payment_link_id": None, "payment_link_url": None, "payment_link_amount": 0,
		}, update_modified=False)
	if not keep_hold:
		_wait_for_a_new_link(row)
	from kamra.assistant_changes import on_link_annulled
	on_link_annulled(link_id, state)


def _site_time(instant):
	"""An ISO 8601 instant as the naive datetime a field keeps (the site's zone)."""
	from datetime import datetime
	from zoneinfo import ZoneInfo

	from frappe.utils import get_system_timezone
	try:
		when = datetime.fromisoformat(str(instant).replace("Z", "+00:00"))
	except ValueError:
		return None
	if when.tzinfo is None:
		return when
	return when.astimezone(ZoneInfo(get_system_timezone())).replace(tzinfo=None, microsecond=0)


def learn_link(name: str, live: dict, known_end=None) -> None:
	"""Keep on an Open link's record what its gateway just said of it: when it
	ends (a record made after its link has no date, and reads as open for ever) or
	that it was cancelled there. What was paid on it comes in by the gateway's event."""
	from frappe.utils import get_datetime

	now = now_datetime()
	if live.get("status") == "cancelled":
		frappe.db.set_value(RECORD, name, {"state": "Annulled", "annulled_at": now}, update_modified=False)
		return
	end = _site_time(live["expires_at"]) if live.get("expires_at") else None
	if live.get("status") == "expired" and (not end or end > now):
		end = now
	if end and (not known_end or get_datetime(known_end).replace(microsecond=0) != end.replace(microsecond=0)):
		frappe.db.set_value(RECORD, name, "expires_at", end, update_modified=False)


def _asks_links(property: str):
	"""(pack, settings) of a gateway that can say how a link stands, or None."""
	from kamra import localization as loc

	muted = frappe.flags.mute_messages
	frappe.flags.mute_messages = True
	try:
		settings = _settings(property)
		pack = loc.pack_for(property)
		if settings.test_mode or not loc.gateway_tells_link_status(pack, settings.gateway):
			return None
		return pack, settings
	except frappe.ValidationError:
		return None  # the property no longer takes payments online
	finally:
		frappe.flags.mute_messages = muted


def gateway_tells(property: str) -> bool:
	"""Whether the property's gateway can be asked how a link stands; asks nothing."""
	return _asks_links(property) is not None


def ask_open_links(property: str, links: list) -> dict:
	"""{link_id: what the gateway says of it now, None if it does not answer} for
	`links` (rows with name, link_id, expires_at), each kept on its record
	(learn_link). Empty when the gateway cannot tell."""
	from kamra import localization as loc

	asks = _asks_links(property) if links else None
	answers = {}
	for link in links if asks else ():
		try:
			live = loc.gateway_link_status(*asks, link.link_id) or None
		except Exception:
			live = None
		answers[link.link_id] = live
		if live:
			learn_link(link.name, live, link.expires_at)
	return answers


def unsettled_payment(reservation: str, answers: dict | None = None) -> dict:
	"""Whether the guest already paid, or is paying, a booking whose money has
	not reached its folio - asked to the gateway, link by link:
	{"state": "paid" | "pending" | "silent" | "none", "since"}. paid: the
	gateway has the money and its event is on the way; pending: it is still
	reviewing the payment made at `since`; silent: it did not answer, so nobody
	knows. A gateway that cannot tell how a link stands is "none". `answers`:
	what it just said of some links (ask_open_links), not asked again."""
	from kamra import localization as loc

	none = {"state": "none", "since": None}
	folios = frappe.get_all("Folio", filters={"reservation": reservation, "folio_type": "Guest"},
	                        pluck="name")
	rows = frappe.get_all(RECORD, filters={"folio": ("in", folios), "state": ("in", ("Open", "Paid"))},
	                      fields=["link_id", "folio", "property"], order_by="creation desc") if folios else []
	if not rows:
		return none
	asks = _asks_links(rows[0].property)
	if not asks:
		return none
	out = none
	for row in rows:
		try:
			live = answers[row.link_id] if row.link_id in (answers or {}) \
				else loc.gateway_link_status(*asks, row.link_id)
		except Exception:
			live = None
		if not live:
			out = {"state": "silent", "since": None}
			continue
		if live.get("status") == "paid":
			reference = live.get("reference")
			if reference and frappe.db.exists("Folio Payment", {"parenttype": "Folio", "parent": row.folio,
			                                                    "reference": reference}):
				continue
			return {"state": "paid", "since": None}
		if live.get("pending_since"):
			return {"state": "pending", "since": _site_time(live["pending_since"])}
	return out


def annul_outdated_links(res, was_total, *, refuse: bool = False, platform_collects: bool = False,
                         company_pays: bool = False, charges_changed: bool = False) -> dict:
	"""A booking whose total just changed (`was_total` is what it was): its
	open links that ask for an amount that is no longer the right one - neither
	what is left to pay nor the deposit still due - are annulled, as a total set
	by hand annuls them. Call it last: the gateway cannot be rolled back.

	What the platform's virtual card still has to pay (card_due) is never the guest's.
	`platform_collects`: the platform has just started to collect it, itself or with its
	virtual card, which leaves another amount to pay here even with the same total: a link
	for no more than that stands, and the desk is told who collects, not to send another.
	`company_pays`: who pays it has changed, and a company on credit may take part of it: what the
	desk asked for stands as long as it is no more than what is left for the guest to pay.
	`charges_changed`: what the hotel charges apart from the total is another (party_change): looked at with the same total.
	`refuse` is for a change the desk is making: a link the gateway says was
	paid, or a gateway that does not answer, raises and the change is undone.
	Without it (a platform's change, a check-in) the change stands and the desk
	is told what could not be annulled.
	{"annulled": [amounts], "notice": what the desk should read | None}"""
	from frappe.utils import flt

	from kamra.api import _DEPOSIT_STATUSES, _deposit_state, _open_stay_links, stay_account
	from kamra.channel_payments import guest_part
	from kamra.localization import money_text
	out = {"annulled": [], "notice": None}
	if not (platform_collects or company_pays or charges_changed) and abs(flt(res.amount_after_tax) - flt(was_total)) < 0.005:
		return out
	links = _open_stay_links(res.name)
	if not links:
		return out

	def shown(amount) -> str:
		return money_text(res.property, amount)

	account = stay_account(res.name)
	due = guest_part(res, account["due"]) if account else None
	# the last room of a group owes the group's part too: a link for its own bill stands
	right = [] if due is None else [due, *([guest_part(res, account["own"])] if account.get("own") else [])]
	if res.status in _DEPOSIT_STATUSES:
		deposit = flt(_deposit_state(res)["due"])
		if deposit > 0 and (due is None or deposit <= due):
			right.append(deposit)
	lines = []
	for link in links:
		if any(abs(link["amount"] - amount) < 0.005 for amount in right) or (
				company_pays and (due is None or link["amount"] < due)) or (
				platform_collects and due is not None and link["amount"] < due):
			continue
		try:
			annul_link(link["link_id"], outdated=True)
		except LinkAlreadyPaid:
			frappe.clear_last_message()  # the gateway's words: the desk reads its own
			text = frappe._("The link of {0} was already paid: nothing was changed. Wait for the "
			                "payment to show on the booking and look at it again.").format(shown(link["amount"]))
			if refuse:
				frappe.throw(text, exc=LinkAlreadyPaid)
			lines.append(lambda a=link["amount"]: frappe._(
				"The link of {0} was already paid with the amount before this change.").format(shown(a)))
			continue
		except LOST:
			raise  # the whole transaction is gone, the change of the total included
		except Exception:
			if refuse:
				raise
			frappe.clear_last_message()
			lines.append(lambda a=link["amount"]: frappe._(
				"The payment link of {0} could not be annulled: annul it on the booking.").format(shown(a)))
			continue
		out["annulled"].append(link["amount"])
		lines.append(lambda a=link["amount"]: frappe._("Payment link of {0} annulled.").format(shown(a)))
	if not lines:
		return out
	if out["annulled"] and platform_collects:
		if due is not None:
			lines.append(lambda: frappe._(
				"{0} already collects this booking. The hotel only takes the extras and the tax: "
				"{1} is left to take.").format(res.get("channel") or frappe._("The OTA"), shown(due)))
	elif out["annulled"] and due:
		lines.append(lambda: frappe._("The booking changed and {0} is left to pay: send a new link.").format(shown(due)))
	out["notice"] = " ".join(line() for line in lines)  # read now, in the panel's language
	with kept_language():
		kept = " ".join(line() for line in lines)
	res.add_comment("Comment", kept)
	if not refuse:
		from kamra.notifications import record
		record(res.property, "front-desk", f"{res.name}: {kept}", doctype="Reservation",
		       name=res.name, route=f"/reservations?open={res.name}")
	return out


def _links_of_ended_group(res) -> list[tuple]:
	"""[(link, amount)] a guest can still pay on the bill of a group whose last
	room is this one, cancelled: nobody is left to pay for."""
	group = res.get("group_booking")
	if not group or frappe.db.exists("Reservation", {
			"group_booking": group, "name": ("!=", res.name), "status": ("not in", ("Cancelled", "No Show"))}):
		return []
	bills = frappe.get_all("Folio", filters={"group_booking": group, "folio_type": "Group"}, pluck="name")
	return [(r.link_id, r.amount) for r in frappe.get_all(
		RECORD, filters={"folio": ("in", bills or [""]), "state": "Open"}, fields=["link_id", "amount"],
		order_by="creation asc")]


def annul_links_of_cancelled(res, refuse_paid: bool = True) -> None:
	"""A cancelled booking leaves no link the guest can still pay. One that was
	paid and whose money is not on the booking yet refuses the cancellation
	(LinkAlreadyPaid), or with `refuse_paid` off rings the desk. A gateway that
	does not answer never keeps a booking alive: the desk is told to annul it."""
	from kamra.api import _open_stay_links
	from kamra.localization import money_text
	from kamra.notifications import record

	links = [(x["link_id"], x["amount"]) for x in _open_stay_links(res.name)] + _links_of_ended_group(res)
	# one the gateway already said was paid (_paid_per_gateway) is not open any more
	known = [] if links else frappe.get_all(RECORD, filters={
		"reservation": res.name, "state": "Paid"}, fields=["link_id", "amount"], limit=1, order_by="creation desc")
	if known and unsettled_payment(res.name)["state"] == "paid":
		links = [(known[0].link_id, known[0].amount)]
	lines, alarm, give_back = [], False, False
	for link_id, amount in links:
		with kept_language():
			shown = money_text(res.property, amount)
		try:
			annul_link(link_id, keep_hold=True)
			lines.append(frappe._("Payment link of {0} annulled.", lang=kept_lang()).format(shown))
		except LinkAlreadyPaid:
			frappe.clear_last_message()  # the gateway's words: the desk reads its own
			if refuse_paid:
				frappe.throw(frappe._("The link of {0} was already paid: the booking was not cancelled. Wait for "
				                      "the payment to show on it and cancel it then.").format(
				                          money_text(res.property, amount)),
				             exc=LinkAlreadyPaid)
			alarm = True
			give_back = True
			lines.append(frappe._("The link of {0} was already paid: give the payment back once it shows on "
			                      "the booking.", lang=kept_lang()).format(shown))
		except LOST:
			raise  # the whole transaction is gone, the cancellation included
		except Exception:
			frappe.clear_last_message()
			alarm = True
			lines.append(frappe._("The payment link of {0} could not be annulled: annul it on the "
			                      "booking.", lang=kept_lang()).format(shown))
	if not lines:
		return
	text = " ".join(lines)
	res.add_comment("Comment", text)
	if alarm:
		record(res.property, "front-desk", f"{res.name}: {text}", doctype="Reservation",
		       name=res.name, route=f"/reservations?open={res.name}", to_author=give_back)


def on_folio_payment(doc, method=None) -> None:
	"""Folio on_update: money that reaches a booking's guest bill by any other
	way (the desk's payment, another link, a group's payment...) closes the
	link the guest was still sent to pay, so the same stay is not paid twice.
	Cheap on every other save: it only queues close_links_paid_another_way,
	after the commit, when a new payment row came in and the bill has an Open
	link. The link's own payment (settle_payment_link) marks its record Paid
	in the same transaction, so the job finds nothing left to close. A stay
	change's link (STAY_CHANGE) is never closed this way. Any other change of what
	a bill of a group owes, whichever room's it is, looks at the links of its
	guests in house (watch_group_links)."""
	before = doc.get_doc_before_save()
	if not before:
		return
	old = {r.name for r in before.get("payments") or []}
	if doc.get("folio_type") == "Guest" and doc.get("reservation") \
			and any(p.name not in old and p.get("payment_kind") != "Refund" and float(p.get("amount") or 0) > 0
			        for p in doc.get("payments") or []) \
			and frappe.db.exists(RECORD, {"folio": doc.name, "state": "Open", "purpose": ("!=", STAY_CHANGE)}):
		# a payment row keeps its folio's `creation` (Frappe gives a child its
		# parent's): the save's own time tells the links sent before it
		frappe.enqueue("kamra.payments.close_links_paid_another_way", queue="short",
		               enqueue_after_commit=True, folio=doc.name, since=str(doc.modified or now_datetime()))
	if round(float(doc.balance or 0) - float(before.balance or 0), 2):
		# the last room in house is asked for its group's bill and for the fees of the
		# rooms that did not come, each on that room's own folio
		from kamra.group_money import group_of
		watch_group_links(group_of(doc.name))


@job_goes_again
def close_links_paid_another_way(folio: str, since: str) -> list[str]:
	"""Annul the Open links of a guest bill sent before a payment that came in
	another way (on_folio_payment); a link sent after it is left alone. Told
	on the booking as a cancelled booking's links are (annul_links_of_cancelled):
	a link the gateway says was paid, or one it could not annul, rings the
	desk. Returns the link ids annulled; with none Open left, nothing."""
	rows = frappe.get_all(RECORD, filters={"folio": folio, "state": "Open", "creation": ("<", since),
	                                       "purpose": ("!=", STAY_CHANGE)},
	                      fields=["link_id", "amount"], order_by="creation asc")
	if not rows:
		return []
	return _annul_and_tell(folio, rows)


def charge_voided(folio: str) -> None:
	"""A charge was taken off a bill: a link sent for it may ask for more than what
	is left. Only queues close_links_over, and only when there is a link."""
	if frappe.db.exists(RECORD, {"folio": folio, "state": "Open", "purpose": ("!=", STAY_CHANGE)}):
		frappe.enqueue("kamra.payments.close_links_over", queue="short", enqueue_after_commit=True, folio=folio)


@job_goes_again
def close_links_over(folio: str) -> list[str]:
	"""Annul the links of a guest bill that ask for more than what is left for the
	guest to pay now (channel_payments.guest_part; all that is left once the desk charged the platform's virtual
	card outside Kamra's bills, card_paid_outside: HR-553e); any other stands."""
	from kamra.channel_payments import card_paid_outside, guest_part

	doc = frappe.get_doc("Folio", folio)
	left = most_a_link_may_charge(doc) if doc.reservation and doc.folio_type == "Guest" else None
	if left is None:
		return []
	res = frappe.get_doc("Reservation", doc.reservation)
	if not card_paid_outside(res):
		left = guest_part(res, left)
	rows = [r for r in frappe.get_all(RECORD, filters={
		"folio": folio, "state": "Open", "purpose": ("!=", STAY_CHANGE)},
		fields=["link_id", "amount"], order_by="creation asc") if float(r.amount) > left + 0.005]
	return _annul_and_tell(folio, rows, outdated=True, keep_hold=False) if rows else []


@kept_language()
def _annul_and_tell(folio: str, rows: list, outdated: bool = False, keep_hold: bool = True) -> list[str]:
	"""Annul these links of a guest bill and tell it on its booking."""
	from kamra.localization import money_text
	from kamra.notifications import record

	doc = frappe.get_doc("Folio", folio)
	annulled, lines, alarm, give_back = [], [], False, False
	came = 0.0  # what was paid on the links before this one, not on the bill yet
	for row in rows:
		shown = money_text(doc.property, row.amount)
		try:
			annul_link(row.link_id, keep_hold=keep_hold, outdated=outdated)
			annulled.append(row.link_id)
			lines.append(frappe._("Payment link of {0} annulled.").format(shown))
		except LinkAlreadyPaid:
			frappe.clear_last_message()  # the gateway's words: the desk reads its own
			alarm = True
			over = _over_once_it_comes(doc, row.amount, came)
			came += float(row.amount)
			give_back = give_back or over > 0
			lines.append(_already_paid(doc.property, row.amount, over))
		except LOST:
			raise  # the whole transaction is gone, what was told of the others included
		except Exception:
			frappe.clear_last_message()
			alarm = True
			lines.append(frappe._("The payment link of {0} could not be annulled: annul it on the "
			                      "booking.").format(shown))
	text = " ".join(lines)
	res = frappe.get_doc("Reservation", doc.reservation)
	res.add_comment("Comment", text)
	if alarm:
		record(res.property, "front-desk", f"{res.name}: {text}", doctype="Reservation",
		       name=res.name, route=f"/reservations?open={res.name}", to_author=give_back)
	from kamra.realtime import notify
	notify(doc, "on_update")
	return annulled


def _over_once_it_comes(folio, amount: float, came: float = 0.0) -> float:
	"""How much of a link paid as it was being annulled is over once its payment is on
	the bill: beyond what is left for the guest to pay (channel_payments.guest_part),
	which is not the part of the platform's virtual card (unless the desk charged it outside
	Kamra's bills, card_paid_outside: HR-553e). `came`: other payments still
	on their way there. All of it when what is left cannot be told."""
	from kamra.channel_payments import card_paid_outside, guest_part

	left = most_a_link_may_charge(folio)
	if left is None:
		return round(float(amount), 2)
	if folio.reservation and folio.folio_type == "Guest":
		res = frappe.get_doc("Reservation", folio.reservation)
		if not card_paid_outside(res):
			left = guest_part(res, left)
	over = round(float(amount) - max(0.0, left - came), 2)
	return over if over > 0.005 else 0.0


def _already_paid(property: str, amount: float, over: float) -> str:
	"""What the desk reads of a link that was paid before it could be annulled."""
	from kamra.localization import money_text

	shown = money_text(property, amount)
	if over >= round(float(amount), 2):
		return frappe._("The link of {0} was already paid: give the payment back once it shows on "
		                "the booking.").format(shown)
	if over:
		return frappe._("The link of {0} was already paid: give {1} back once the payment shows on "
		                "the booking.").format(shown, money_text(property, over))
	return frappe._("The link of {0} was already paid: wait for the payment to show on the booking.").format(shown)


def _group_links(group: str) -> list:
	"""The links the guests in house of a group can still pay on their own bills."""
	stays = frappe.get_all("Reservation", filters={"group_booking": group, "status": "Checked In"}, pluck="name")
	folios = frappe.get_all("Folio", filters={"reservation": ("in", stays), "folio_type": "Guest"},
	                        pluck="name") if stays else []
	return frappe.get_all(RECORD, filters={"folio": ("in", folios), "state": "Open", "purpose": ("!=", STAY_CHANGE)},
	                      fields=["link_id", "amount", "folio"], order_by="creation asc") if folios else []


def watch_group_links(group: str | None) -> None:
	"""A bill of the group, or who is in the group, changed: the link of its last room
	may ask for a part that somebody paid, or that another room settles now. Only
	queues close_group_links, and only when there is a link."""
	if group and _group_links(group):
		frappe.enqueue("kamra.payments.close_group_links", queue="short", enqueue_after_commit=True, group=group)


@job_goes_again
def close_group_links(group: str) -> list[str]:
	"""Annul the links of a group's guests in house that ask for more than what is
	left to pay now; any other stands."""
	from kamra.api import stay_due

	annulled = []
	for row in _group_links(group):
		due = stay_due(frappe.db.get_value("Folio", row.folio, "reservation"))
		if due is not None and float(row.amount) > due + 0.005:
			annulled += _annul_and_tell(row.folio, [row], outdated=True)
	return annulled


def folio_account(folio) -> dict | None:
	"""{"total", "paid", "due"} of a folio's bill now. The stay's guest bill is
	the booking's (api.stay_account) until it ends; None when it cannot be told
	(a folio with nothing on it yet that is not a booking's own)."""
	from frappe.utils import flt

	if folio.reservation and folio.folio_type == "Guest":
		if frappe.db.get_value("Reservation", folio.reservation, "status") not in (
				"Checked Out", "No Show", "Cancelled"):
			from kamra.api import stay_account
			return stay_account(folio.reservation)
	elif not folio.get("charges"):
		return None
	over, due = 0.0, flt(folio.balance)
	if folio.reservation and folio.folio_type == "Guest":
		from kamra.channel_payments import over_on_card
		over, due = over_on_card(frappe.db.get_value("Reservation", folio.reservation, [
			"name", "status", "ota_collect"], as_dict=True), {"due": due})
	return {"total": round(flt(folio.grand_total), 2), "paid": round(flt(folio.payments_total) - over, 2),
	        "due": max(0.0, due)}


def most_a_link_may_charge(folio, account: dict | None = None) -> float | None:
	"""What is left to pay on a folio's bill now (folio_account): a link never
	takes more. Of a stay to come or in house, nor what the desk took for it
	outside Kamra's bills (Caja Mayor): only what is left after it, the figure of
	the booking's page (channel_payments.paid_outside_now, D-HR-172). None when it
	cannot be told. `account`: folio_account's, when the caller has it already."""
	account = folio_account(folio) if account is None else account
	if not account:
		return None
	due = account["due"]
	if folio.reservation and folio.folio_type == "Guest" and due > 0:
		from kamra.channel_payments import paid_outside_now
		res = frappe.db.get_value("Reservation", folio.reservation, [
			"name", "status", "ota_collect", "group_booking", "property"], as_dict=True)
		got = paid_outside_now(res) if res else None
		if got:
			due = round(max(0.0, min(due, got["left"])), 2)
	return due


def booking_deposit_link(reservation: str, amount: float,
                         return_url: str | None = None, guest_page: bool = False) -> dict:
	"""A link for a booking's deposit on its guest folio (opened if it has
	none yet), as the desk's deposit link - for callers that send the guest
	back to a page of their own. It ends with the booking's hold.
	`guest_page`: the link is the hotel's own payment page where the
	gateway's provider offers one (create_payment_link)."""
	from kamra.folio import open_folio

	res = frappe.get_doc("Reservation", reservation)
	return create_payment_link(open_folio(res), amount=amount, purpose="Booking deposit",
	                           return_url=return_url, expires_at=res.hold_expires_on, keep_hold=True,
	                           guest_page=guest_page)


@bell_if_over("folio_name")
def settle_payment_link(folio_name: str, link_id: str, amount: float,
                        mode: str = "Payment Link",
                        reference: str | None = None,
                        fx: dict | None = None) -> bool:
	"""Post money received through a link, once per link payment. Money that
	arrives before the guest does is an Advance on the booking: it counts
	toward the deposit and confirms a held booking. On a group's bill it is every
	room's (kamra.group_deposit), not the main room's own.

	A gateway may report how the guest paid (mode) and which payment this
	is (reference): a link can be paid more than once, so the payment's own
	reference, when there is one, is what makes a retried event a no-op.

	A gateway that charged the guest in another currency than the link's
	may say so (fx: currency, fx_amount, exchange_rate): the row keeps it,
	as a desk FX payment does, and amount stays the property-currency
	value the link asked for."""
	from kamra.business_date import get_business_date
	key = reference or link_id
	folio = frappe.get_doc("Folio", folio_name)
	if amount <= 0 or any(p.reference == key for p in folio.payments):
		return False
	res = frappe.get_doc("Reservation", folio.reservation) \
		if folio.reservation else None
	pre_arrival = bool(res and res.status in (
		"Confirmed", "Pending Payment", "Held"))
	folio.append("payments", {
		# the hotel's day, as its refund and the till count it
		"posting_date": get_business_date(folio.property),
		"payment_kind": "Advance" if pre_arrival else "Payment",
		"mode": mode or "Payment Link",
		"amount": amount,
		"reference": key,
		# a payment the gateway named is one it can be asked to give back
		# (gateway_refunds); a desk payment with a typed slip number is not
		"idempotency_key": gateway_payment_key(reference) if reference else None,
		**_fx_fields(fx),
	})
	from kamra.folio import _recalculate
	_recalculate(folio)
	folio.save(ignore_permissions=True)
	try:
		from kamra.ledger import record_payment_ledger
		record_payment_ledger(folio, folio.payments[-1].as_dict())
	except LOST:
		raise  # the transaction is gone, the payment row with it
	except Exception:
		from kamra.privacy import guest_traceback
		frappe.log_error(title="ledger payment-link write failed", message=guest_traceback(folio))
	if pre_arrival and folio.folio_type != "Group":
		frappe.db.set_value("Reservation", res.name, "advance_paid",
		                    float(res.advance_paid or 0) + amount)
		if res.status in ("Pending Payment", "Held"):
			from kamra.api import _confirm_status
			# set_value moved the booking on: saving the copy loaded above
			# would fail its timestamp check and undo advance_paid.
			res.reload()
			_confirm_status(res)
	from kamra.group_deposit import money_came_in
	money_came_in(folio.name)
	if res and res.status == "Checked In" and folio.folio_type == "Guest":
		from kamra.group_money import pay_group_part
		pay_group_part(res.name, folio.name, amount, mode or "Payment Link")
	from kamra.savings import log_action
	log_action("payment_received", "Folio", folio.name, folio.property,
	           minutes_saved=3,
	           rationale=f"{amount:,.0f} {'deposit ' if pre_arrival else ''}"
	                     f"auto-posted from payment link",
	           agent_name="Payments", channel="API")
	_record_paid(link_id)
	# a guest's change of dates waiting for this payment is applied now, once
	# (kamra.assistant_changes); it never fails the payment itself
	from kamra.assistant_changes import on_link_paid
	on_link_paid(folio.name, link_id, amount)
	return True


def _record_paid(link_id: str) -> None:
	"""The link's record once its money is posted: an open link is Paid; one
	the desk had annulled or replaced keeps its state and is flagged as paid
	late, for Finance. Links sent before the record existed have none."""
	row = frappe.db.get_value(RECORD, {"link_id": link_id}, ["name", "state"], as_dict=True)
	if not row:
		return
	if row.state == "Open":
		frappe.db.set_value(RECORD, row.name, "state", "Paid", update_modified=False)
	elif row.state in ("Annulled", "Replaced"):
		frappe.db.set_value(RECORD, row.name, "late_payment", 1, update_modified=False)


def _fx_fields(fx: dict | None) -> dict:
	"""The foreign-currency part of a gateway payment row, or nothing."""
	if not fx or not fx.get("currency") or not fx.get("fx_amount"):
		return {}
	return {"currency": fx["currency"], "fx_amount": float(fx["fx_amount"]),
	        "exchange_rate": float(fx.get("exchange_rate") or 0)}


def handle_webhook(gateway: str, payload: bytes, headers: dict) -> dict:
	"""Settle a gateway's "link paid" event. Idempotent: a retried event
	never posts the same payment twice. A bad signature raises. The
	provider may add mode, reference and fx to what it parses (see
	settle_payment_link)."""
	from kamra import localization as loc

	paid = loc.parse_payment_webhook(gateway, payload, headers, _settings)
	if not paid:
		return {"ignored": True}
	if paid["folio"].startswith("VB:"):
		from kamra.banquet_ops import settle_term_link
		posted = settle_term_link(paid["folio"], paid["link_id"], paid["amount"])
		return {"ok": True, "function": paid["folio"][3:].partition(":")[0], "posted": posted}
	posted = settle_payment_link(paid["folio"], paid["link_id"], paid["amount"],
	                             mode=paid.get("mode") or "Payment Link",
	                             reference=paid.get("reference"),
	                             fx=paid.get("fx"))
	return {"ok": True, "folio": paid["folio"], "posted": posted}


GATEWAY_KEY = "gateway:"
# how long refund_via_gateway answers a repeated idempotency key with its
# first answer instead of asking the gateway again
REFUND_REPLAY_SECONDS = 24 * 3600


def gateway_payment_key(payment_reference: str) -> str:
	"""The idempotency key of a payment the gateway posted and named: its
	mark on the folio (namespaced, as imported bookings carry import:…)."""
	return GATEWAY_KEY + payment_reference


def gateway_refund_reference(kind: str, payment_reference: str,
                             refund_id: str | None = None) -> str:
	"""The reference of money a gateway gave back: it names the payment it
	returns - "refund:<payment>:<refund id>" or "chargeback:<payment>" - so
	refunded_for_payment can tell how much of each payment is left."""
	return ":".join(x for x in (kind, payment_reference, refund_id) if x)


def refunded_for_payment(folio, payment_reference: str) -> float:
	"""How much of one gateway payment has already come back (refunds and
	chargebacks posted by record_gateway_refund)."""
	total = 0.0
	for p in folio.payments:
		if p.payment_kind != "Refund" or not p.reference:
			continue
		rest = p.reference.partition(":")[2]
		if rest == payment_reference or rest.startswith(payment_reference + ":"):
			total += -float(p.amount or 0)
	return total


def record_gateway_refund(folio_name: str, reference: str, amount: float,
                          mode: str, reason: str, fx: dict | None = None) -> dict:
	"""Post money that already went back through the gateway - a refund or a
	chargeback - once per reference (see gateway_refund_reference).

	Unlike a desk refund there is no till (nothing left the drawer), no PIN
	and no guest-credit check: the money is gone, the folio has to say so.
	as with a desk refund. A closed folio is left alone, unless what was paid on
	it is on its group's bill: it counts there. `fx` is what went back
	in the currency the guest was charged in (see settle_payment_link)."""
	from kamra.group_money import bill_with_money_of, settle_folio
	if float(amount) <= 0:
		frappe.throw(frappe._("Refund amount must be positive."))
	settle_folio(folio_name)
	doc = frappe.get_doc("Folio", folio_name)
	if doc.status == "Closed":
		if any(p.reference == reference for p in doc.payments):
			return {"posted": False, "reason": "duplicate"}
		bill = bill_with_money_of(doc, reference)
		if not bill:
			return {"posted": False, "reason": "folio_closed"}
		doc = frappe.get_doc("Folio", bill)
	if any(p.reference == reference for p in doc.payments):
		return {"posted": False, "reason": "duplicate"}
	from kamra.api import _prearrival_advance_refund_ledger
	from kamra.business_date import get_business_date
	from kamra.localization import default_currency, money_text, pack_for
	ledger = _prearrival_advance_refund_ledger(doc)
	currency = (frappe.get_cached_value("Property", doc.property, "currency")
	            or default_currency(pack_for(doc.property)))
	doc.append("payments", {
		"posting_date": get_business_date(doc.property),
		"payment_kind": "Refund",
		"mode": mode or "Payment Link",
		"amount": -float(amount),
		"reference": reference,
		"currency": currency,
		**({**_fx_fields(fx), "fx_amount": -float(fx["fx_amount"])} if _fx_fields(fx) else {}),
	})
	from kamra.folio import _recalculate
	_recalculate(doc)
	doc.save(ignore_permissions=True)
	try:
		from kamra.ledger import record_payment_ledger
		record_payment_ledger(doc, doc.payments[-1].as_dict(), ledger=ledger)
	except LOST:
		raise  # the transaction is gone, the refund row with it
	except Exception:
		from kamra.privacy import guest_traceback
		frappe.log_error(title="ledger gateway-refund write failed", message=guest_traceback(doc))
	if ledger == "Deposit" and doc.reservation and doc.folio_type != "Group":
		paid = float(frappe.db.get_value(
			"Reservation", doc.reservation, "advance_paid") or 0)
		frappe.db.set_value("Reservation", doc.reservation, "advance_paid",
		                    max(0.0, round(paid - float(amount), 2)))
	from kamra.group_deposit import money_went_out
	if money_went_out(doc.name):
		doc.reload()
	from kamra.savings import log_action
	log_action("folio_refund", "Folio", doc.name, doc.property,
	           rationale=f"{money_text(doc.property, amount)} returned at the "
	                     f"gateway ({reference}): {str(reason or '')[:100]}",
	           agent_name="Payments", channel="API")
	return {"posted": True, "balance": float(doc.balance or 0)}


def _refunding_provider(property: str):
	"""(settings, provider) of the property's gateway when it gives money
	back (its provider has refund()), else None. Says nothing to the user:
	the folio only asks so as to offer the button."""
	from kamra import localization as loc

	muted = frappe.flags.mute_messages
	frappe.flags.mute_messages = True
	try:
		settings = _settings(property)
		provider = loc._provider(loc.pack_for(property), settings.gateway)
	except frappe.ValidationError:
		return None
	finally:
		frappe.flags.mute_messages = muted
	return (settings, provider) if callable(getattr(provider, "refund", None)) else None


@frappe.whitelist()
@require_roles("Finance", "Front Desk")
def gateway_refunds(folio: str) -> dict:
	"""What the folio's Refund button may ask back through the property's
	gateway (refund_via_gateway): each payment the gateway posted and named
	(see settle_payment_link), with how much of it is left once its refunds
	and chargebacks are counted. Nothing on a closed folio or when the
	gateway gives no money back.
	{"gateway": name | None, "payments": [{"reference", "amount", "left"}]}"""
	doc = frappe.get_doc("Folio", folio)
	gateway = _refunding_provider(doc.property) if doc.status != "Closed" else None
	if not gateway:
		return {"gateway": None, "payments": []}
	from kamra.api import _due_back, _group_room_back, _left_of_payment
	out = []
	# a group's room still to come: no more than is due back of it, the rest pays the group's rooms (HR-547)
	back = _group_room_back(doc)
	for p in doc.payments:
		if (p.payment_kind == "Refund" or float(p.amount or 0) <= 0 or not p.reference
				or p.idempotency_key != gateway_payment_key(p.reference)):
			continue
		left = _left_of_payment(doc, p) if back is None else min(_left_of_payment(doc, p), back)
		# no more than the bill has in the guest's favour, as at the desk: what it passed to the group's bill is not (HR-551)
		left = round(min(left, _due_back(doc, left, p.mode, p.name)), 2)
		if left > 0.005:
			out.append({"reference": p.reference, "amount": float(p.amount), "left": left})
	return {"gateway": gateway[0].gateway, "payments": out}


@frappe.whitelist(methods=["POST"])
@require_roles("Finance", "Front Desk")
def refund_via_gateway(folio: str, reference: str, amount: float,
                       reason: str, idempotency_key: str | None = None) -> dict:
	"""Ask the property's gateway to give back (part of) one payment.

	Posts nothing: the gateway reports the refund and record_gateway_refund
	posts it, so the folio has a single writer for gateway money. Returns the
	provider's {"status": "approved" | "pending" | "rejected", "message"?}.

	With an idempotency key (one per refund the desk asks, kept on its
	retries) a repeat - a double press, a retry after a lost answer - gets
	the first answer back, with "idempotent_replay", and the gateway is not
	asked again; with another amount or payment it is "rejected", saying what
	was asked. A refused refund is not remembered: asking again asks. A
	provider whose refund() takes `idempotency_key` gets it too, so a retry
	that does reach the gateway is the same refund there."""
	from kamra import localization as loc

	amount = float(amount)
	key = (idempotency_key or "").strip()
	replay_key = f"kamra_gateway_refund:{folio}:{key}" if key else ""
	if replay_key:
		# serialize asks on this folio so a repeat waits for the first answer
		frappe.db.get_value("Folio", folio, "name", for_update=True)
		first = frappe.cache.get_value(replay_key)
		if first:
			asked = first.get("asked")
			if asked and (asked[0] != reference or abs(asked[1] - amount) > 0.005):
				# another refund, not that one: nothing is asked, and the desk is told what was
				prop = frappe.db.get_value("Folio", folio, "property")
				return {"status": "rejected", "idempotent_replay": 1, "message": frappe._(
					"A refund of {0} was already requested before the connection dropped. "
					"If this one of {1} is another, request it again.").format(
						loc.money_text(prop, asked[1]), loc.money_text(prop, amount))}
			return {**{k: v for k, v in first.items() if k != "asked"}, "idempotent_replay": 1}
	if amount <= 0:
		frappe.throw(frappe._("Refund amount must be positive."))
	if not (reason or "").strip():
		frappe.throw(frappe._("A refund reason is required."))
	from kamra.group_money import settle_folio
	settle_folio(folio)  # its balance as the desk's refund reads it
	doc = frappe.get_doc("Folio", folio)
	if doc.status == "Closed":
		frappe.throw(frappe._("This folio is closed."))
	paid = next((p for p in doc.payments
	             if p.reference == reference and p.payment_kind != "Refund"
	             and float(p.amount or 0) > 0), None)
	if not paid:
		frappe.throw(frappe._("No gateway payment {0} on this folio.").format(reference))
	from kamra.api import _left_of_payment, _refuse_more_than_due, _refuse_over_the_group
	left = _left_of_payment(doc, paid)
	if amount > left + 0.005:
		frappe.throw(frappe._("Only {0} of this payment is left to refund.").format(
			loc.money_text(doc.property, left)))
	_refuse_over_the_group(doc, amount)
	# no more than the bill has in the guest's favour, as the desk's refund (HR-551)
	_refuse_more_than_due(doc, amount, paid.mode, paid.name)
	settings = _settings(doc.property)
	provider = loc._provider(loc.pack_for(doc.property), settings.gateway)
	refund = getattr(provider, "refund", None)
	if not callable(refund):
		loc._not_offered(frappe._("Refunds through {0}").format(settings.gateway))
	extra = {"idempotency_key": key} if key and loc._takes(refund, "idempotency_key") else {}
	out = refund(settings, reference=reference, amount=amount,
	             reason=reason.strip(), **extra)
	if replay_key and (out or {}).get("status") != "rejected":
		frappe.cache.set_value(replay_key, {**(out or {}), "asked": [reference, amount]},
		                       expires_in_sec=REFUND_REPLAY_SECONDS)
	from kamra.savings import log_action
	rationale = (f"{loc.money_text(doc.property, amount)} of {reference} "
	             f"asked back at {settings.gateway}: "
	             f"{(out or {}).get('status')}")
	try:
		log_action("gateway_refund_requested", "Folio", doc.name, doc.property,
		           rationale=rationale, channel="API")
	except frappe.QueryDeadlockError:
		# the gateway has the ask and nothing of ours was written (the folio
		# row comes from its notice): start clean and log it again, so the
		# desk gets the gateway's answer
		frappe.db.rollback()
		log_action("gateway_refund_requested", "Folio", doc.name, doc.property,
		           rationale=rationale, channel="API")
	return out


def _webhook(gateway: str) -> dict:
	headers = {k.lower(): v for k, v in (frappe.request.headers or {}).items()}
	out = handle_webhook(gateway, frappe.request.get_data() or b"{}", headers)
	frappe.db.commit()  # nosemgrep: frappe-manual-commit -- persists the completed operation before returning to an external/public caller; reviewed as intentional
	return out


@frappe.whitelist(allow_guest=True, methods=["POST"])
def razorpay_webhook():
	"""Razorpay calls this on payment_link.paid. Point the webhook at
	/api/method/kamra.payments.razorpay_webhook"""
	return _webhook("Razorpay")


@frappe.whitelist(allow_guest=True, methods=["POST"])
def cashfree_webhook():
	"""Cashfree posts here for every link (set per link as notify_url)."""
	return _webhook("Cashfree")


@frappe.whitelist()
@require_perm("Folio", "audit_voids")
def gateway_info(property: str, gateway: str = "") -> dict:
	"""What the Payments settings card shows beside the keys: where the
	gateway reports payments, and where to open an account."""
	from kamra import localization as loc

	pack = loc.pack_for(property)
	if not gateway:
		gateway = frappe.db.get_value("Payment Gateway Settings",
		                              {"property": property}, "gateway") \
			or (loc.payment_gateways(pack) or [""])[0]
	return loc.gateway_info(pack, gateway)
