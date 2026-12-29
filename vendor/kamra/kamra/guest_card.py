"""The guest's own card on the registration card (D-HR-203): where the country pack asks for it
(CARD_DECLARATION), a guest who paid the stay with a card of their own declares it on the
card they sign, naming the last 4 digits of the card. Never for a platform's virtual card, cash, a
transfer, a gateway's balance or what a platform collected.

One answer for the check-in step, the printed card and the signature (`declared`). The digits of a
payment taken at the gateway come from it, once (`look`), into Folio Payment.card_last4; so do those of a
card charged in the hotel's account there outside Kamra and written down with its number, only when that
payment stands and is of the same money. Those of any other card charged at the desk are asked once for the
whole booking (Reservation.guest_card_last4).
Only the last 4 digits are ever read or kept.
"""

from __future__ import annotations

import re
import time

import frappe
from frappe import _
from frappe.utils import cint, flt

from kamra.authz import require_perm
from kamra.lost_race import retry_lost_race, stay_property

CENT = 0.005
# the most the desk types for one booking: the card, and «paid with another card too»
TYPED_MAX = 2
# how long the gateway is waited for, in all, before the desk is asked instead
WAIT_S = 3.0
# how long it is left alone after it did not answer, and what it said was no card is remembered
RETRY_S, NO_CARD_S = 60, 90 * 24 * 3600
# how long it is remembered that a number the desk wrote is not a payment that can be told by it
NOT_IT_S = 24 * 3600
_FOUR = re.compile(r"[0-9]{4}")
# the gateway's own number of a payment, as the desk writes it. Never as long as a card's: that leaves Kamra for nobody
_OPERATION = re.compile(r"[1-9][0-9]{8,11}")


def _asked_here(property: str) -> bool:
	from kamra.localization import card_declaration, pack_for
	return card_declaration(pack_for(property))


def _payments(res) -> tuple[list, dict]:
	"""(what was paid on the stay's own bills, {payment: what went back of it}). A gateway's refund names
	the payment by its reference, and may be on the group's bill."""
	group = res.get("group_booking") or ""
	rows = frappe.db.sql(
		"""SELECT p.name, p.mode, p.amount, p.payment_kind, p.reference, p.idempotency_key, p.refund_of,
		          p.guest_card, p.card_last4, f.reservation AS stay, f.folio_type
		   FROM `tabFolio Payment` p JOIN `tabFolio` f ON f.name = p.parent
		   WHERE p.parenttype = 'Folio' AND f.folio_type IN ('Guest', 'Group')
		     AND (f.reservation = %(res)s OR (%(group)s != '' AND f.folio_type = 'Group' AND f.group_booking = %(group)s))
		   ORDER BY p.creation, p.idx""", {"res": res.name, "group": group}, as_dict=True)
	taken = [p for p in rows if p.stay == res.name and flt(p.amount) > CENT]
	back: dict = {}
	for r in rows:
		if flt(r.amount) >= 0:
			continue
		of = r.reference.partition(":")[2] if r.payment_kind == "Refund" and r.reference else ""
		for p in taken:
			if r.refund_of == p.name or (of and p.reference and not r.refund_of
			                             and (of == p.reference or of.startswith(p.reference + ":"))):
				back[p.name] = back.get(p.name, 0.0) - flt(r.amount)
	return taken, back


def _cards(res) -> tuple[list, list]:
	"""(payments taken at the gateway, payments by the guest's own card at the desk) that the hotel still has."""
	from kamra.channel_payments import VIRTUAL_CARD, is_virtual_card_payment
	from kamra.folio import ADVANCE_FROM, ADVANCE_TO
	from kamra.localization import card_payment_modes, pack_for
	from kamra.payments import GATEWAY_KEY
	by_card = card_payment_modes(pack_for(res.property))
	taken, back = _payments(res)
	gateway, desk = [], []
	for p in taken:
		if p.payment_kind not in ("Payment", "Advance") or is_virtual_card_payment(p) \
				or (p.reference or "").startswith((ADVANCE_FROM, ADVANCE_TO)):
			continue
		p.left = flt(p.amount) - back.get(p.name, 0.0)
		if p.left <= CENT:
			continue
		# with the platform's virtual card on the booking, only a card the desk said was the guest's: the payment may
		# have been charged to the virtual one, by a payment link too
		if res.get("ota_collect") == VIRTUAL_CARD and not cint(p.guest_card):
			continue
		if (p.idempotency_key or "").startswith(GATEWAY_KEY):
			gateway.append(p)
		elif p.mode in by_card:
			desk.append(p)
	return gateway, desk


def _operation(res, p) -> str:
	"""The gateway's number of a payment the desk wrote down, or "" when its reference is anything else. On a
	platform's booking that does not say who collects, or on the bill of a group with a room of a platform's virtual
	card, the card may be the platform's: the desk is asked."""
	from kamra.channel_payments import VIRTUAL_CARD
	number = (p.reference or "").strip()
	if not _OPERATION.fullmatch(number) or (res.get("channel") and not res.get("ota_collect")):
		return ""
	if p.folio_type == "Group" and res.get("group_booking") and frappe.db.exists(
			"Reservation", {"group_booking": res.group_booking, "ota_collect": VIRTUAL_CARD}):
		return ""
	return number


def _to_look(res, gateway: list, desk: list) -> list:
	"""The payments whose digits the gateway is still to be asked; its own first. None the desk wrote down once it
	typed the guest's card: that stands, and may be signed already."""
	written = [] if _typed(res.get("guest_card_last4")) else [p for p in desk if _operation(res, p)]
	return [p for p in (*gateway, *written)
	        if not p.card_last4 and p.reference and not _told("none", p.name) and not _told("wait", p.name)]


def _paid_outside(res, known: float) -> bool:
	"""Whether an app says the guest paid by another card of their own outside Kamra's bills (hook
	kamra_guest_card_outside). `known`: what the bills have from cards whose digits are known."""
	return any(frappe.get_attr(method)(res.name, known) for method in frappe.get_hooks("kamra_guest_card_outside") or [])


def _key(what: str, payment: str) -> str:
	return f"kamra_guest_card:{what}:{payment}"


def _told(what: str, payment: str) -> bool:
	return bool(frappe.cache.get_value(_key(what, payment), use_local_cache=False))


def _typed(value: str | None) -> list[str]:
	return list(dict.fromkeys(_FOUR.findall(value or "")))


def declared(res) -> dict | None:
	"""What the guest declares of the stay, or None when they paid it with no card of their own:
	{cards: the last 4 digits of each card, typed: those the desk wrote, by_hand: some card's digits only the
	guest knows, ask: they are still to ask, pending: the gateway was not asked yet}. Asks nothing outside."""
	if not _asked_here(res.property):
		return None
	gateway, desk = _cards(res)
	waiting = [p for p in gateway if not p.card_last4 and not _told("none", p.name)]
	pending = bool(_to_look(res, gateway, desk))
	known = [p for p in (*gateway, *desk) if p.card_last4]
	# a gateway's payment is a card till the gateway says it was not: its way to pay may not say so («Payment Link»)
	by_hand = bool(waiting) or any(not p.card_last4 for p in desk) or _paid_outside(res, sum(p.left for p in known))
	if not (known or by_hand):
		return None
	typed = _typed(res.get("guest_card_last4"))
	cards = list(dict.fromkeys([*(p.card_last4 for p in known), *(typed if by_hand else [])]))
	return {"cards": cards, "typed": typed, "by_hand": by_hand, "ask": by_hand and not typed,
	        "pending": pending}


def look(res) -> None:
	"""Asks the gateway, once, the digits of the cards charged there, and keeps them on their payments. One that was
	no card (a balance) is remembered, and so is a number written by the desk that is not that payment; when it does
	not answer in time, the desk is asked."""
	if not _asked_here(res.property):
		return
	gateway, desk = _cards(res)
	todo = _to_look(res, gateway, desk)
	if not todo:
		return
	ask = _asker(res)
	until = time.monotonic() + WAIT_S
	for p in todo:
		left = until - time.monotonic()
		try:
			last4 = ask(p, p in desk, left) if ask and left > 0.2 else False
			if last4 and _FOUR.fullmatch(str(last4)):
				frappe.db.set_value("Folio Payment", p.name, "card_last4", str(last4), update_modified=False)
		except Exception:  # whatever failed, the check-in goes on: the desk asks the guest
			last4 = False
		if last4 is False:
			until = 0.0  # it does not answer: the others are not waited for either
			frappe.cache.set_value(_key("wait", p.name), 1, expires_in_sec=RETRY_S)
		elif not last4:
			frappe.cache.set_value(_key("none", p.name), 1, expires_in_sec=NOT_IT_S if p in desk else NO_CARD_S)


def _asker(res):
	"""ask(payment, whether the desk wrote it down, timeout): the digits, or None for a payment that was no card or
	is not the one written down. By the gateway's own `card_last4(settings, reference, timeout)` and
	`desk_card_last4(settings, number, amount, timeout)`. None where the property's gateway cannot tell."""
	from kamra import localization as loc
	from kamra.payments import _settings
	muted = frappe.flags.mute_messages
	frappe.flags.mute_messages = True
	try:
		settings = _settings(res.property)
		provider = loc._provider(loc.pack_for(res.property), settings.gateway)
	except frappe.ValidationError:
		return None
	finally:
		frappe.flags.mute_messages = muted
	own, written = getattr(provider, "card_last4", None), getattr(provider, "desk_card_last4", None)

	def ask(p, by_desk: bool, timeout: float):
		if not by_desk:
			return own(settings, p.reference, timeout) if callable(own) else False
		number = _operation(res, p)
		if not callable(written) or _written_elsewhere(res, number):
			return None
		return written(settings, number, flt(p.amount), timeout)

	return ask


def _written_elsewhere(res, number: str) -> bool:
	"""Whether another booking has a payment with the same number, not given back whole: one of the two is wrong, and
	nobody knows which."""
	return bool(frappe.db.sql(
		"""SELECT p.name FROM `tabFolio Payment` p JOIN `tabFolio` f ON f.name = p.parent
		   WHERE p.parenttype = 'Folio' AND p.amount > 0 AND TRIM(p.reference) = %s
		     AND IFNULL(f.reservation, '') != %s
		     AND p.amount + IFNULL((SELECT SUM(b.amount) FROM `tabFolio Payment` b
		                            WHERE b.refund_of = p.name AND b.amount < 0), 0) > %s LIMIT 1""", (number, res.name, CENT)))


def signed(res, card: dict | None, records: dict | None = None) -> bool:
	"""Whether the signature kept on the booking stands for the card as it prints now. One given online, or before
	these cards were on it, does not: the guest never read the declaration."""
	if not res.get("precheckin_signature"):
		return False
	return not card or covers(res, card, records, "screen")


def copies(res, card: dict | None) -> int:
	"""Whose ID document the card, as it prints now, lets the hotel copy: the guest's (1) or, for a stay of two or more,
	also that of who stays with them (2). One with a signature on it says what it said when they signed: nobody's (0)
	if online or before the card asked."""
	from kamra.checkin import _records
	if signed(res, card):
		return cint((_records(res).get("registration_card") or {}).get("copy"))
	main = (res.guest_name or "").strip().casefold()  # may be on the register too (house_people._people_of)
	named = 1 + sum((o.full_name or "").strip().casefold() != main for o in res.get("occupants") or [])
	return 2 if max(cint(res.adults) + cint(res.children), named) > 1 else 1


def covers(res, card: dict, records: dict | None = None, method: str | None = None) -> bool:
	"""Whether what was signed at the desk (on screen or on paper) had every card the guest declares now."""
	from kamra.checkin import _records
	rec = (_records(res) if records is None else records).get("registration_card") or {}
	return rec.get("state") == "done" and (not method or rec.get("method") == method) and not card["ask"] \
		and set(card["cards"]) <= set(rec.get("cards") or [])


def for_printing(res) -> dict | None:
	"""`declared` for the printed card, with the city and whether who opened it may write the digits."""
	card = declared(res)
	if not card:
		return None
	return {**card, "city": frappe.db.get_value("Property", res.property, "city") or "",
	        "can_save": bool(frappe.has_permission("Reservation", "guided_check_in", ignore_share_permissions=True))}


@frappe.whitelist(methods=["POST"])
@require_perm("Reservation", "guided_check_in")
def find_guest_card(reservation: str):
	"""The registration card step opens: the gateway is asked the digits it has. Returns the flow."""
	from kamra.checkin import _res, checkin_flow
	look(_res(reservation))
	return checkin_flow(reservation)


@frappe.whitelist(methods=["POST"])
@require_perm("Reservation", "guided_check_in")
@retry_lost_race(turn=stay_property)
def save_guest_card(reservation: str, last4):
	"""The desk writes the last 4 digits of the card (or of the two cards) the guest paid with, as they say
	them: one answer for the booking, that can be corrected. Returns the flow."""
	from kamra.checkin import _res, checkin_flow
	res = _res(reservation)
	if isinstance(last4, str) and last4.strip().startswith("["):
		last4 = frappe.parse_json(last4)
	given = [str(x).strip() for x in (last4 if isinstance(last4, list) else str(last4 or "").split(","))]
	if not given or len(given) > TYPED_MAX or not all(_FOUR.fullmatch(x) for x in given):
		frappe.throw(_("Type the 4 numbers."))
	kept = ",".join(dict.fromkeys(given))
	if kept != (res.get("guest_card_last4") or ""):
		frappe.db.set_value("Reservation", res.name, "guest_card_last4", kept, update_modified=False)
		from kamra.savings import log_action
		log_action("guest_card_last4", "Reservation", res.name, res.property,
		           rationale="Desk wrote the last 4 digits of the card the guest paid with")
	return checkin_flow(reservation)
