"""How many people a confirmed booking is for, changed by the desk before check-in ("Change guests").

The total follows the party by the same code as every other change of a stay (api._reprice_preview, the one the save
runs), and the desk sees it before it saves: change_party wants that figure back. The desk may also keep the total as it
is, and charge the party's price later. A platform's booking always keeps it, whoever priced it here: what the platform
sold is not the hotel's to change by adding a guest. What is already paid is never touched; what is left to pay follows
the total."""

from __future__ import annotations

import frappe
from frappe import _
from frappe.utils import cint, flt

from kamra.authz import require_perm
from kamra.lost_race import retry_lost_race, stay_property


def _collected_there(doc) -> bool:
	"""The platform takes the guest's money, itself or with its virtual card: the hotel cannot change the price here
	(api._stay_total_blocker)."""
	from kamra.channel_manager import canonical_channel
	from kamra.channel_payments import PLATFORM, PLATFORM_ALWAYS, VIRTUAL_CARD
	collect = doc.get("ota_collect")
	return collect in (PLATFORM, VIRTUAL_CARD) or (
		not collect and canonical_channel(doc.get("channel")) in PLATFORM_ALWAYS)


def _why_kept(doc) -> str | None:
	"""Why the total, or part of it, does not follow the party: `collected` (the platform charges it), `platform` (it set
	the price), `whole` (typed as a whole at the desk) or `nights` (some nights have a typed price). None when it does."""
	if doc.source == "OTA":
		return "collected" if _collected_there(doc) else "platform"
	if any(flt(r.get("hand_price")) > 0 for r in doc.stay_night_rows()):
		return "nights"
	return None if cint(doc.get("auto_price")) else "whole"


def _require_room_for_them(doc) -> None:
	"""The rule the save applies (Reservation.validate_occupancy), said with the way out: another room first."""
	try:
		doc.validate_occupancy()
	except frappe.ValidationError:
		kind = frappe.db.get_value("Room Type", doc.room_type, ["room_type_name", "max_total_occupants"], as_dict=True)
		sleeps = cint(kind.max_total_occupants)
		people = cint(doc.adults) + max(0, cint(doc.children) - cint(doc.get("infants"))) + cint(doc.get("over_capacity_guests"))
		if cint(doc.adults) < 1 or not sleeps or people <= sleeps:
			raise  # not a matter of how many they are: its own words
		frappe.clear_last_message()
		name = kind.room_type_name or doc.room_type
		if doc.room:
			text = _("Room {0} ({1}) sleeps {2}. To add guests, change the room first.").format(
				frappe.db.get_value("Room", doc.room, "room_number") or doc.room, name, sleeps)
		else:
			text = _("A {0} room sleeps {1}. To add guests, change the room first.").format(name, sleeps)
		frappe.throw(text, title=_("Room capacity"))


def _keep_the_price(doc, out: dict) -> dict:
	"""No night moves: the lock is keyed again, as a move to another room that keeps the price does (api.move_reservation).
	Nights added later take the rate of the party the booking is for then."""
	if out["reprices"]:
		doc.rate_lock_key = doc.rate_lock_key_for(doc.quote_inputs())
		doc.price_kept_for = doc.sold_as_key()
		out.update(new_amount=out["current_amount"], difference=0.0, needs_confirmation=False, reprices=False, nights=[])
	return out


def _put_party(doc, adults, children, keep_price=0) -> dict:
	"""Put the new party on the booking, in memory, and what its bill becomes (api._reprice_preview's answer). The preview
	and the save both run it. The party it already has changes nothing, but on a booking whose price was kept: that one
	may still take the price of its party."""
	from kamra.api import _reprice_preview, _unchanged_price
	if doc.status != "Confirmed":
		frappe.throw(_("Guests can only be changed on a confirmed booking, before check-in."))
	adults = cint(adults)
	children = cint(doc.children) if children in (None, "") else max(0, cint(children))
	if (adults, children) == (cint(doc.adults), cint(doc.children)):
		if cint(keep_price) or doc.source == "OTA" or not doc.get("price_kept_for") \
				or doc.price_kept_for != doc.sold_as_key():
			return _unchanged_price(doc)
		doc.rate_lock_key = doc.price_kept_for = None
		return _reprice_preview(doc)
	changes = {"adults": adults, "children": children}
	if cint(doc.get("infants")) > children:
		changes["infants"] = children
	doc.update(changes)
	_require_room_for_them(doc)
	out = _reprice_preview(doc, **changes)
	return _keep_the_price(doc, out) if cint(keep_price) or doc.source == "OTA" else out


@frappe.whitelist()
@require_perm("Reservation", "plan_stays")
@retry_lost_race
def party_preview(reservation: str, adults: int, children: int | None = None) -> dict:
	"""What another number of guests would do to a confirmed booking, before anything changes: the total now and after
	(`current_amount`, `new_amount`), what is paid and what is left to pay after it (`new_balance`, below zero when the
	guest is in credit; `kept_balance`, when the total is kept as it is), and why the total does not follow the party, when
	it does not (`kept`, see _why_kept, and `channel`). Refused when the room does not sleep them. Nothing is written.
	change_party wants the total the desk chose back as expected_total: `new_amount`, or `current_amount` with
	keep_price=1. Who may: api._can_price_booking. Not an agent tool."""
	from kamra.api import _invoiced_beyond, _require_booking_price_right, _stay_balance_after, _unchanged_price
	from kamra.crs import assert_property_access
	_require_booking_price_right()
	doc = frappe.get_doc("Reservation", reservation)
	assert_property_access(doc.property)
	was = (cint(doc.adults), cint(doc.children))
	_paid, kept_balance = _stay_balance_after(doc, _unchanged_price(doc))
	out = _put_party(doc, adults, children)
	now = (cint(doc.adults), cint(doc.children))
	paid, balance = _stay_balance_after(doc, out)
	return {
		"current": {"adults": was[0], "children": was[1]}, "adults": now[0], "children": now[1],
		"changes": now != was,
		"current_amount": out["current_amount"], "new_amount": out["new_amount"], "difference": out["difference"],
		"paid": paid, "new_balance": balance, "kept_balance": kept_balance, "invoiced": _invoiced_beyond(doc, out["new_amount"]),
		"kept": _why_kept(doc), "channel": (doc.get("channel") or "OTA") if doc.source == "OTA" else None,
	}


@frappe.whitelist(methods=["POST"])
@require_perm("Reservation", "plan_stays")
@retry_lost_race(turn=stay_property)
def change_party(reservation: str, adults: int, children: int | None = None, expected_total=None,
                 keep_price: int = 0) -> dict:
	"""Change how many guests a confirmed booking is for. Call party_preview first, show its new total and pass it as
	`expected_total`: the save is refused when the booking's new total is another by then. keep_price=1 changes the guests
	alone: no night moves, and expected_total is the total it has. Without it, the nights, their tax, what the
	booking page asks for and the bill follow the total, and a payment link for another amount is annulled. The guest is
	told nothing. Who may: api._can_price_booking. Not an agent tool."""
	from kamra.api import _advance_with_total, _require_booking_price_right, _require_shown_total
	from kamra.crs import assert_property_access
	from kamra.kamra.doctype.reservation.reservation import lock_property_for_inventory
	from kamra.localization import money_text
	from kamra.payments import annul_outdated_links
	_require_booking_price_right()
	property = frappe.db.get_value("Reservation", reservation, "property")
	assert_property_access(property)
	# the property before the booking, as a platform's change takes them
	lock_property_for_inventory(property)
	doc = frappe.get_doc("Reservation", reservation, for_update=True)
	was, was_total, was_tax = (cint(doc.adults), cint(doc.children)), flt(doc.amount_after_tax), flt(doc.tax_amount)
	out = _put_party(doc, adults, children, keep_price)
	_require_shown_total(property, out, expected_total)
	now = (cint(doc.adults), cint(doc.children))
	if now == was and not out["reprices"]:
		return {"ok": True, "adults": now[0], "children": now[1], "previous_amount": was_total,
		        "amount_after_tax": was_total, "link_notice": None}
	if out["needs_confirmation"]:
		advance = _advance_with_total(frappe._dict(doc.as_dict(), amount_after_tax=out["new_amount"]), was_total, was_tax)
		if advance is not None:
			doc.advance_due = advance
	doc.save(ignore_permissions=True)  # the role was checked above; a Revenue Manager has no write
	if abs(flt(doc.amount_after_tax) - out["new_amount"]) >= 0.005:
		frappe.throw(_("The new total could not be saved as {0}. Nothing was changed.").format(
			money_text(property, out["new_amount"])))
	_record(doc, was, was_total)
	# last, because the gateway cannot be rolled back
	links = annul_outdated_links(doc, was_total, refuse=True)
	return {"ok": True, "adults": now[0], "children": now[1], "previous_amount": was_total,
	        "amount_after_tax": flt(doc.amount_after_tax), "link_notice": links["notice"]}


def _record(doc, was: tuple[int, int], was_total: float) -> None:
	"""The trail of the change: a comment on the booking and the action log, with the total's change or that it was kept."""
	from kamra.localization import money_text
	from kamra.panel_language import kept_language
	from kamra.savings import log_action
	before, after = money_text(doc.property, was_total), money_text(doc.property, doc.amount_after_tax)
	now, same = (cint(doc.adults), cint(doc.children)), abs(flt(doc.amount_after_tax) - was_total) < 0.005
	with kept_language():
		doc.add_comment("Comment", " ".join([
			*([_("Guests changed: adults {0} → {1}, children {2} → {3}.").format(was[0], now[0], was[1], now[1])]
			  if now != was else []),
			_("The total stays at {0}.").format(after) if same else _("Total changed from {0} to {1}.").format(before, after)]))
	log_action("change_party", "Reservation", doc.name, doc.property,
	           rationale=f"Guests {was[0]}+{was[1]} → {now[0]}+{now[1]}; "
	                     + (f"price kept: {after}" if same else f"re-priced {before} → {after}"))
