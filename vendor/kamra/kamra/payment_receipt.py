"""Send the guest the confirmation of their payment again, from the
booking's drawer (HR-476).

The desk asked for a button next to "Send payment link" that emails the
guest, once more, the receipt of the payment they made: only when the
booking is paid in full. The server says whether it can go and why not;
the drawer only shows it.

When (in this order, the first that fails is the reason):

1. the booking is confirmed, in house or checked out (RECEIPT_STATUSES);
2. its bill can be worked out now (_stay_balance; `unknown` is a row
   another writer holds);
3. it is paid in full: something paid and nothing due, the figures the
   drawer shows (kamra.api._stay_balance), nothing worked out here;
4. the guest paid something: the last payment line of the booking's guest
   bill (else of the group bill it heads) that is money from the guest -
   not the platform's virtual card (channel_payments.is_virtual_card_payment),
   not what the platform collected (OTA Prepaid), not an advance moved
   between bills (kamra.folio.ADVANCE_FROM/ADVANCE_TO);
5. the guest has an email address (guest_email.of_booking).

The email goes to the guest of the booking, never to whoever paid a link.
Kamra's own is a plain note of that payment; an app may send its own
receipt instead (override_whitelisted_methods on email_payment_receipt,
reusing payment_receipt_to_email and log_payment_receipt_email). The same
permission as a payment link and a cap of five an hour per booking. Each
send lands in the savings ledger, without the address.
"""

from __future__ import annotations

import frappe
from frappe.rate_limiter import rate_limit
from frappe.utils import escape_html, flt

from kamra.authz import assert_property_access, require_perm
from kamra.reads import reads_only

RECEIPT_STATUSES = ("Confirmed", "Checked In", "Checked Out")
_CENT = 0.005
_GUEST_KINDS = ("Payment", "Advance")


def _guest_rows(folios: list[str]) -> list:
	"""The payment lines of `folios`, the last one first (by date, then by
	its place on the bill: never by creation)."""
	if not folios:
		return []
	return frappe.get_all(
		"Folio Payment",
		filters={"parenttype": "Folio", "parent": ("in", folios), "payment_kind": ("in", _GUEST_KINDS),
		         "amount": (">", 0)},
		fields=["name", "mode", "reference", "idempotency_key"],
		order_by="posting_date desc, idx desc")


def _from_the_guest(p) -> bool:
	from kamra.channel_payments import is_virtual_card_payment
	from kamra.folio import ADVANCE_FROM, ADVANCE_TO

	if is_virtual_card_payment(p) or p.mode == "OTA Prepaid":
		return False
	reference = p.reference or ""
	return not (reference.startswith(ADVANCE_FROM) or reference.startswith(ADVANCE_TO))


def _last_guest_payment(res) -> str | None:
	"""The name of the last payment the guest made on this booking: on its
	guest bill, else on the group bill it heads. None if there is none."""
	for folio_type in ("Guest", "Group"):
		folios = frappe.get_all("Folio", filters={"reservation": res.name, "folio_type": folio_type}, pluck="name")
		for p in _guest_rows(folios):
			if _from_the_guest(p):
				return p.name
	return None


def _booking(reservation: str | None):
	if not reservation:
		frappe.throw(frappe._("Name the booking."))
	res = frappe.get_doc("Reservation", reservation)
	assert_property_access(res.property)
	return res


def _check(reservation: str) -> tuple[dict | None, str | None]:
	"""({"reservation": doc, "email", "row", "money"}, None) when the payment
	confirmation of `reservation` can be sent now, else (None, why not)."""
	from kamra.api import _booking_guest_email, _stay_balance
	from kamra.channel_payments import paid_outside_shown

	res = _booking(reservation)
	if res.status not in RECEIPT_STATUSES:
		return None, "Only for a confirmed, in-house or checked-out booking."
	money = _stay_balance(res.name)
	if money.get("unknown"):
		return None, "The bill of this booking is being updated: try again in a minute."
	# `covered`: what the main room of its group, or a company on credit, still pays for it (in
	# house or gone, the guest's own bill is apart from the company's: theirs is paid);
	# `group_owes`: in house, what its group's bill, where its nights are, still lacks, after what the desk took for it
	# outside Kamra's bills (Caja Mayor), as the booking's page says
	if not (flt(money.get("paid")) > _CENT and flt(money.get("due")) <= _CENT and (
			flt(money.get("covered")) <= _CENT or res.status in ("Checked In", "Checked Out"))
	        and (flt(money.get("group_owes")) <= _CENT
	             or flt(paid_outside_shown({res.name: money})[res.name].get("group_owes")) <= _CENT)):
		return None, "Available once the booking is paid in full."
	row = _last_guest_payment(res)
	if not row:
		return None, "There is no payment from the guest to confirm."
	email = _booking_guest_email(res)
	if not email:
		return None, "The guest has no email address: add one to send the payment confirmation."
	return {"reservation": res, "email": email, "row": row, "money": money}, None


@frappe.whitelist()
@require_perm("Folio", "bill")
@reads_only
def payment_receipt_recipient(reservation: str) -> dict:
	"""Where "Resend payment confirmation" goes: {"email", "reason"} - the
	guest's email, or None and why the button is off."""
	data, reason = _check(reservation)
	return {"email": data["email"] if data else None, "reason": reason}


def payment_receipt_to_email(reservation: str) -> dict:
	"""What _check gives once the confirmation can be sent; raises with the
	reason otherwise."""
	data, reason = _check(reservation)
	if reason:
		frappe.throw(reason)
	return data


def log_payment_receipt_email(res) -> None:
	"""The resent confirmation in the savings ledger (no address)."""
	from kamra.savings import log_action

	log_action("email_payment_receipt", "Reservation", res.name, res.property, minutes_saved=1,
	           rationale=f"Payment confirmation of {res.name} emailed to the guest again")


@frappe.whitelist(methods=["POST"])
@require_perm("Folio", "bill")
@rate_limit(key="reservation", limit=5, seconds=3600)
def email_payment_receipt(reservation: str) -> dict:
	"""Email the guest of a booking paid in full the confirmation of their
	last payment (payment_receipt_to_email). One email per call."""
	from kamra import localization as loc

	data = payment_receipt_to_email(reservation)
	res = data["reservation"]
	prop = frappe.get_cached_value("Property", res.property, "property_name") or res.property
	currency = (frappe.get_cached_value("Property", res.property, "currency")
	            or loc.default_currency(loc.pack_for(res.property)) or "").upper()
	amount = flt(frappe.db.get_value("Folio Payment", data["row"], "amount"))
	frappe.sendmail(
		recipients=[data["email"]],
		subject=f"Your payment for booking {res.name} at {prop}",
		message=(f"<p>Hello {escape_html(res.guest_name or '')},</p>"
		         f"<p>We have received your payment of {escape_html(currency)} {amount:,.2f} for booking "
		         f"{escape_html(res.name)} at {escape_html(prop)}; it is paid in full.</p>"),
		reference_doctype="Reservation", reference_name=res.name)
	log_payment_receipt_email(res)
	return {"sent_to": data["email"]}
