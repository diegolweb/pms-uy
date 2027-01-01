"""Folio lifecycle: open at check-in, post nightly charges, settle, close.

All amounts flow from the deterministic pricing engine. GST is carried
per line so a folio can mix rates (room 5/18%, F&B 5%) and still produce
a correct multi-rate invoice - the PRD's FR-60.
"""

import json
from decimal import ROUND_HALF_UP, Decimal

import frappe
from frappe.utils import add_days, getdate, now_datetime, nowdate

from kamra.over_paid import bell_if_over
from kamra.reads import once, once_of, stay_doc

CENT = Decimal("0.01")  # the least a folio can owe or hold
FNB_GST = 5.0  # F&B / meal-plan GST rate (India default; kept for imports)

# how the folio lines of a voucher start, and those for its share of the room
# levy. Each night takes its own (post_room_night, sync_voucher), with the night
# in stay_date; a folio opened before that has one line for the whole stay
VOUCHER_LINE = "Booking discount (voucher)"
# the key of an early departure charge for every night not slept: what those
# nights were booked for follows it (_booked_rounding)
EARLY_BOOKED = "early-departure-booked:"
VOUCHER_ON_LEVY = VOUCHER_LINE + " on "

# SQL on `tabFolio Charge` fc: a line that is neither voided nor a void's
# reversal. Both stay on the folio (void_charge) and net to zero, so sums
# need nothing; counts of rooms sold and "already posted" checks do.
NOT_VOIDED = """(IFNULL(fc.reversal_of, '') = '' AND NOT EXISTS (
	SELECT 1 FROM `tabFolio Charge` v
	WHERE v.parent = fc.parent AND v.reversal_of = fc.name))"""

# SQL on `tabFolio Charge` fc: a line that stands on its own posting date,
# for the day's statistics and audit checks. A line voided the same day
# drops out with its reversal; one voided on a later business date still
# stands on its own date, and its reversal is an adjustment on the void
# date (OPERA dates the adjustment of a past revenue date on the current
# business date: the closed day is not restated). A reversal line is never
# a room sold. Sums need nothing: each day's lines add up on their own.
STANDS_ON_ITS_DATE = """(IFNULL(fc.reversal_of, '') = '' AND NOT EXISTS (
	SELECT 1 FROM `tabFolio Charge` v
	WHERE v.parent = fc.parent AND v.reversal_of = fc.name
	  AND v.posting_date = fc.posting_date))"""

# SQL on `tabFolio Charge` fc, the one place that says what a booking's total
# already holds: the voucher's discount, what an open folio takes beforehand for
# the stay itself (the cleaning fee, the pets) and the nights posted before the
# guest arrives, with what goes with a night. A line the desk typed
# (auto_posted 0) is an extra, whatever its type.
VOUCHER_CHARGE = f"""(fc.auto_posted = 1 AND fc.charge_type = 'Discount'
	AND LOCATE('{VOUCHER_LINE}', IFNULL(fc.description, '')) = 1)"""
VOUCHER_OR_ITS_VOID = f"""(fc.auto_posted = 1 AND LOCATE('{VOUCHER_LINE}', IFNULL(fc.description, '')) > 0)"""
BOOKING_CHARGES = ("Cleaning Fee", "Pet Charge", "Room", "Room Levy", "Extra Guests", "Meal Plan", "Rate Adjustment")
IN_BOOKING_TOTAL = f"""({VOUCHER_CHARGE} OR (fc.auto_posted = 1
	AND fc.charge_type IN {BOOKING_CHARGES}))"""

# SQL on `tabFolio Charge` fc: what a booking's total holds that is not still to come:
# its lines on a bill, and the fees of the stay even when voided. A fee goes on the
# folio once (_post_stay_fee): taken off, or put again by hand or at the tax of the
# guest's document, it is not billed a second time.
BILLED_OF_TOTAL = f"""(({NOT_VOIDED} AND {IN_BOOKING_TOTAL}) OR (fc.auto_posted = 1
	AND IFNULL(fc.reversal_of, '') = '' AND fc.charge_type IN ('Cleaning Fee', 'Pet Charge')))"""


def _fnb_gst(property):
	from kamra.localization import pack_for
	return pack_for(property).fnb_tax_rate(property)


def _recalculate(folio):
	charges = tax = Decimal(0)
	stays: dict = {}
	fees: dict = {}
	anchors: dict = {}
	for c in folio.charges:
		amount = Decimal(str(c.amount or 0))
		rate = Decimal(str(c.gst_rate or 0))
		c.gst_amount = float(amount * rate / 100)
		c.total = float(amount + amount * rate / 100)
		charges += amount
		tax += amount * rate / 100
		if c.get("auto_posted") and (c.charge_type in BOOKING_CHARGES or (
				c.charge_type == "Discount" and VOUCHER_LINE in (c.description or ""))):
			stay = c.get("reservation") or folio.get("reservation")
			stays[stay] = stays.get(stay, Decimal(0)) + amount + amount * rate / 100
		elif c.get("auto_posted") and c.charge_type == "Early Departure":
			stay = c.get("reservation") or folio.get("reservation")
			fees[stay] = fees.get(stay, Decimal(0)) + amount + amount * rate / 100
			key = c.get("idempotency_key") or ""
			if amount > 0 and key.startswith(EARLY_BOOKED):
				anchors[stay] = tuple(Decimal(x) for x in key[len(EARLY_BOOKED):].split(":"))
	tax += _booked_rounding(stays, fees, anchors)
	paid = sum(Decimal(str(p.amount or 0)) for p in folio.payments)
	folio.charges_total = float(charges)
	folio.tax_total = float(tax)
	folio.grand_total = float(charges + tax)
	folio.payments_total = float(paid)
	# under a cent nobody can pay it or give it back: it is the tax's rounding
	# (no net in cents plus 10% makes 1700), not a debt or a credit
	balance = charges + tax - paid
	folio.balance = float(balance) if abs(balance) >= CENT else 0.0


def _booked_rounding(stays: dict, fees: dict | None = None, anchors: dict | None = None) -> Decimal:
	"""{stay: what its lines of the booking's total add up to} -> what makes each
	stay whose lines are all there cost what it was booked for. No net in cents
	plus 10% makes 1.600: the lines of a stay end half a cent off its total, and
	the half cents of the rooms of a group on one bill added up to a cent nobody
	booked, given back at the last check-out. It is the tax's rounding.

	`fees` {stay: its early departure charge}, `anchors` {stay: (its total
	before it was cut short, what the nights the charge forgave add up to)}
	(EARLY_BOOKED, checkout.apply_early_departure): the nights slept and the
	charge cost what was booked less what the nights forgiven were booked for.
	A charge for every night is the whole total (743.45; a 1,600 typed is 1,600,
	not 1,600.01; what a platform took); one night of a 1,600 typed in four,
	slept one, is 1,600 - 800. Any other charge (a stay priced by the night)
	costs, with the nights slept, what they add up to rounded once, as their
	invoice says: 87.85 + 10% on two nights of three is 193.27."""
	out = Decimal(0)
	fees, anchors = fees or {}, anchors or {}
	for stay, lines in stays.items():
		booked = stay and once(("booked", stay), lambda stay=stay: frappe.db.get_value("Reservation", stay, "amount_after_tax"))
		if booked is not None and booked is not False and abs(Decimal(str(booked)) - lines) < CENT:
			fee, anchor = fees.get(stay, Decimal(0)), anchors.get(stay)
			if fee > 0 and anchor:
				before, forgiven = anchor
				out += before - forgiven.quantize(CENT, ROUND_HALF_UP) - lines - fee
			elif fee > 0:
				whole = lines + fee
				out += whole.quantize(CENT, ROUND_HALF_UP) - whole
			else:
				out += Decimal(str(booked)) - lines
	return out


def shown_line_totals(folio) -> dict[str, float]:
	"""{row: what the line costs as a screen shows it, in cents} of a bill, so its lines add up to its total
	(grand_total) on every screen that lists them. A line keeps its tax to the fraction of a cent (_recalculate)
	and the bill rounds the stay once (_booked_rounding): two nights of 66.67 + 10% are 73.34 each on their own and
	146.67 together (HR lote 67, L67-p-2). The cent the lines' own rounding leaves goes on the stay's last night (a
	room night, else another line of the booking's total), so the nights say what the bill charges. Only what is
	shown: no line, no figure the bill keeps, changes."""
	rows = list(folio.get("charges") or [])
	shown = {c.name: Decimal(str(c.total or 0)).quantize(CENT, ROUND_HALF_UP) for c in rows}
	off = Decimal(str(folio.get("grand_total") or 0)).quantize(CENT, ROUND_HALF_UP) - sum(shown.values(), Decimal(0))
	# half a cent a line at most, and the cent the bill rounds a stay by: more is not rounding, so it is not hidden
	if off and abs(off) <= CENT * (len(rows) + 2) / 2:
		voided = {c.reversal_of for c in rows if c.get("reversal_of")}
		kept = [c for c in rows if c.get("auto_posted") and c.charge_type in BOOKING_CHARGES and float(c.amount or 0) > 0
		        and not c.get("reversal_of") and c.name not in voided]
		last = max(kept, key=lambda c: (c.charge_type == "Room", str(c.get("stay_date") or c.posting_date or ""),
		                                c.idx or 0), default=None)
		if last is not None:
			shown[last.name] += off
	return {name: float(x) for name, x in shown.items()}


def restate_stay_folios(reservation: str) -> None:
	"""The open bills holding lines of a stay whose total changed, worked out
	again: _booked_rounding reads that total, so a bill saved before (a stay
	that leaves early, other dates, a total typed) keeps the half cent of the
	old one, and the check-out sheet and Today read what the bill stored.
	Only its figures: no line, no payment, no ledger entry changes."""
	names = frappe.db.sql(
		"""SELECT DISTINCT f.name FROM `tabFolio` f
		   LEFT JOIN `tabFolio Charge` fc ON fc.parent = f.name AND fc.parenttype = 'Folio'
		   WHERE f.status != 'Closed' AND (f.reservation = %(res)s OR fc.reservation = %(res)s)""",
		{"res": reservation}, pluck=True)
	fields = ("charges_total", "tax_total", "grand_total", "payments_total", "balance")
	for name in names:
		doc = frappe.get_doc("Folio", name)
		was = {k: float(doc.get(k) or 0) for k in fields}
		_recalculate(doc)
		now = {k: float(doc.get(k) or 0) for k in fields}
		if now != was:
			frappe.db.set_value("Folio", name, now, update_modified=False)


def open_folio(reservation, ended: bool = False) -> str:
	"""Open (or return) the folio for a reservation. Called at check-in.

	`ended`: the stay will not happen (a cancellation, a no-show), so the folio
	does not take the stay's own lines (void_stay_lines)."""
	ended = ended or reservation.get("status") in ("Cancelled", "No Show")
	existing = _guest_folio_of(reservation.name)
	if existing:
		_post_addons(reservation, existing)
		if not ended:
			_post_pet_charge(reservation, existing)
		return existing
	folio = frappe.get_doc({
		"doctype": "Folio",
		"property": reservation.property,
		"reservation": reservation.name,
		"guest": reservation.guest,
		"status": "Open",
		"opened_on": now_datetime(),
	})
	_recalculate(folio)
	from kamra.ledger import save_folio
	save_folio(folio)
	if reservation.flags.get("carried_forward"):
		# an in-house guest moved over at go-live: the old system billed
		# the one-time fees, and they arrive inside the opening balance
		return folio.name
	_post_addons(reservation, folio.name)
	if not ended:
		_post_cleaning_fee(reservation, folio.name)
		_post_pet_charge(reservation, folio.name)
	return folio.name


def _guest_folio_of(name: str) -> str | None:
	"""The stay's Guest folio, the newest."""
	return once_of("guest folio", name, _guest_folios_of, of="folio")


def _guest_folios_of(names) -> dict:
	out = dict.fromkeys(names)
	out.update(frappe.get_all("Folio", filters={"reservation": ("in", list(names)), "folio_type": "Guest"},
	                          fields=["reservation", "name"], order_by="creation asc", as_list=True))
	return out


def stay_lines(reservation: str, outside: tuple | None = None) -> list[dict]:
	"""[{folio, row, total, charge_type, night}]: the lines on the stay's open folios that are inside
	the booking's total (IN_BOOKING_TOTAL): the cleaning fee, the pets, and the
	nights billed in advance with their voucher. A line moved here from another
	stay is not one; one of this stay on its group's bill is. `outside`
	(check-in, check-out): only those of a night out of these dates. Without it, also
	what the desk charged for more guests than the platform sold (party_difference):
	apart from the total, but of the stay, so it goes with it."""
	ci, co = outside or (None, None)
	lines = frappe.db.sql(
		"""
		SELECT f.name AS folio, fc.name AS `row`, fc.total, fc.charge_type,
		       COALESCE(fc.stay_date, fc.posting_date) AS night
		FROM `tabFolio Charge` fc JOIN `tabFolio` f ON fc.parent = f.name
		WHERE f.status != 'Closed'
		  AND (fc.reservation = %(res)s
		       OR (IFNULL(fc.reservation, '') = '' AND f.reservation = %(res)s
		           AND IFNULL(f.folio_type, '') NOT IN ('Group', 'Account')))
		  AND """ + NOT_VOIDED + " AND " + IN_BOOKING_TOTAL + """
		  AND (%(co)s IS NULL OR (fc.charge_type NOT IN ('Cleaning Fee', 'Pet Charge')
		       AND (COALESCE(fc.stay_date, fc.posting_date) < %(ci)s
		            OR COALESCE(fc.stay_date, fc.posting_date) >= %(co)s)))
		ORDER BY f.creation, fc.idx
		""",
		{"res": reservation, "ci": ci, "co": co}, as_dict=True)
	return lines if outside else lines + [
		frappe._dict(folio=x.folio, row=x.row, total=x.total, charge_type=x.charge_type, night=x.night)
		for x in party_lines(reservation) if x.status != "Closed"]


PARTY_DIFFERENCE = "party-difference:"  # Folio Charge.idempotency_key: + the booking it is of


def party_mark(key: str | None) -> str | None:
	"""The mark of a line that charges the difference of a booking's party, kept when
	the line is corrected, moved or split: without it that charge would be put again."""
	return key if (key or "").startswith(PARTY_DIFFERENCE) else None


def party_lines(reservation: str) -> list[dict]:
	"""The lines that stand of the charge for more guests than the platform sold, on
	whatever bill they are: one, or its parts if the desk split it."""
	return frappe.db.sql(
		"""
		SELECT f.name AS folio, f.status, fc.name AS `row`, fc.amount, fc.total, fc.gst_rate, fc.charge_type,
		       COALESCE(fc.stay_date, fc.posting_date) AS night
		FROM `tabFolio Charge` fc JOIN `tabFolio` f ON fc.parent = f.name
		WHERE fc.idempotency_key = %s AND fc.parenttype = 'Folio' AND fc.amount > 0
		  AND """ + NOT_VOIDED + """
		  AND NOT EXISTS (SELECT 1 FROM `tabFolio Charge` x WHERE x.parent = fc.parent AND x.corrects_row = fc.name)
		ORDER BY f.creation, fc.idx
		""", PARTY_DIFFERENCE + reservation, as_dict=True)


def party_difference(reservation: str) -> dict | None:
	"""{row, folio, amount, total, stuck}: the charge at the hotel for more guests than
	the platform sold (party_change), one a booking, before tax and with it; None when
	there is none. `stuck`: "closed" when its bill is, "split" when the desk cut it in
	parts, and then it is only changed on the bill."""
	lines = party_lines(reservation)
	if not lines:
		return None
	stuck = "closed" if any(x.status == "Closed" for x in lines) else "split" if len(lines) > 1 else None
	return frappe._dict(row=lines[0].row, folio=lines[0].folio, amount=round(sum(float(x.amount) for x in lines), 2),
	                    total=round(sum(float(x.total) for x in lines), 2), stuck=stuck)


def extras_on_bills(names: list) -> dict[str, float]:
	"""{booking: what its guest bill adds to the booking's total}: its lines less
	those the total already holds (IN_BOOKING_TOTAL). A line moved here from
	another stay is an extra too. With it goes the Company folio of a stay whose
	company has no credit, the guest's to pay (api._guest_folio_sums)."""
	if not names:
		return {}
	return {name: float(total or 0) for name, total in frappe.db.sql(
		"""
		SELECT f.reservation, COALESCE(SUM(fc.total), 0)
		FROM `tabFolio Charge` fc JOIN `tabFolio` f ON fc.parent = f.name
		JOIN `tabReservation` r ON r.name = f.reservation
		LEFT JOIN `tabCorporate Account` c ON c.name = r.company
		WHERE f.reservation IN %(names)s
		  AND (f.folio_type = 'Guest' OR (f.folio_type = 'Company' AND IFNULL(c.credit_allowed, 0) = 0
		       AND EXISTS (SELECT 1 FROM `tabFolio` g WHERE g.reservation = f.reservation AND g.folio_type = 'Guest')))
		  AND """ + NOT_VOIDED + """
		  AND NOT (IFNULL(fc.reservation, '') IN ('', f.reservation)
		           AND """ + IN_BOOKING_TOTAL + """)
		GROUP BY f.reservation
		""", {"names": list(names)})}


def extras_on_bill(reservation: str) -> float:
	"""extras_on_bills for one booking."""
	return extras_on_bills([reservation]).get(reservation, 0.0)


def extras_to_bill(names: list) -> dict[str, float]:
	"""{booking: the extras chosen at booking that are on no bill yet}: they go on
	it when it opens (_post_addons), and from then on extras_on_bills has them."""
	waiting = frappe.get_all("Stay Addon", filters={"parenttype": "Reservation", "parent": ("in", list(names) or [""]),
	                                                "posted": 0}, pluck="parent", distinct=True)
	return {name: waiting_extras(stay_doc(name)) for name in waiting}


def waiting_extras(reservation) -> float:
	"""extras_to_bill for one booking, as it is in memory."""
	return round(sum(float(a.amount or 0) * (1 + addon_tax(reservation, a) / 100)
	                 for a in reservation.get("addons") or [] if not a.posted), 2)


def addon_tax(reservation, addon, posting_date=None) -> float:
	"""The tax % of an extra chosen at booking: the one its line carries on the
	bill, asked for before the bill opens too, so the guest is asked what they
	will be charged (L45-23). An app's tax rules may set it by the stay
	(`kamra_charge_tax_rate`, as in api._resolve_charge_gst; here there is no
	bill yet and `reservation` is the booking itself); else the experience's own."""
	return _booked_tax(reservation, "Misc", addon.description or addon.experience,
	                   float(addon.gst_rate or 0), posting_date)


def _booked_tax(reservation, charge_type: str, description: str, rate: float, posting_date=None) -> float:
	"""The tax % an app's rules give to something booked that is on no bill yet, or `rate`."""
	for path in frappe.get_hooks("kamra_charge_tax_rate") or []:
		rate = float(frappe.get_attr(path)(
			property=reservation.property, charge_type=charge_type, description=description,
			is_alcohol=0, rate=rate, folio=None, reservation=reservation, posting_date=posting_date))
	return rate


def _charged_apart(res) -> bool:
	"""Whether a booking has something its bill may charge beyond its total: an
	agreed extra guest, pets or a cleaning fee. Read from its row; else, whether
	its bill has one already: a fee charged before the hotel took it off its
	settings stays on the bill, and the page gave it back where the check-out
	does not (73A)."""
	if float(res.get("over_capacity_charge") or 0) > 0 or int(res.get("pets") or 0) > 0 \
			or float(frappe.get_cached_value("Property", res.property, "cleaning_fee") or 0) > 0:
		return True
	snap = res.get("quote_snapshot") or ""
	if '"component": "cleaning_fee"' in (snap if isinstance(snap, str) else json.dumps(snap)):
		return True
	return bool(res.get("name")) and bool(once_of("fees", res.name, _fees_billed_of))


def beyond_total(res, stands: bool = True) -> float:
	"""What the stay's bill will charge that the booking's total (amount_after_tax)
	does not say: the extra guests and the fees the hotel charges apart on a price
	that came as a whole (a platform's), and the tax on them. Below 0 when the total
	says more. Whoever reads the total as what the stay costs adds it. `res`: the
	booking, or its row with what _charged_apart reads.

	0 for a booking with none of them, which is all that is looked at, and for one
	that will not happen. A fee already on a bill counts by its line: with
	`stands`, only if it was not voided (the one put in its place is an extra,
	extras_on_bills); without, voided too, as BILLED_OF_TOTAL takes it off."""
	if not res.get("name") or res.get("status") in ("Cancelled", "No Show") or not _charged_apart(res):
		return 0.0
	if res.get("doctype") != "Reservation":
		return once(("beyond", res.name, stands), lambda: _beyond_total(stay_doc(res.name), stands), of=("stay", res.name))
	return _beyond_total(res, stands)


def _beyond_total(res, stands: bool) -> float:
	"""beyond_total of a booking that has something its bill charges apart."""
	nights = res.stay_night_rows()
	if not nights:  # booked before rates were locked
		return 0.0
	left = res._voucher_left(nights, res.discount_amount)
	bill = sum(sum(res._night_money(row, left=left)) for row in nights) \
		+ sum(res._fixed_levy_money(len(nights), nights[0].gst_rate)) + stay_fees_money(res, stands)
	more = res._money_digits(bill - float(res.amount_after_tax or 0))
	# each night is rounded on its own (Reservation._total_follows_nights)
	return more if abs(more) > 0.01 * (len(nights) + 1) else 0.0


def stay_fees_money(res, stands: bool = True) -> float:
	"""What the stay's one-time fees (the cleaning fee, the pets: STAY_FEES) cost on its bills, their tax included (that of
	the guest's document too, _stay_fee): each by its line once posted (with `stands`, only if it was not voided), else as
	booked. `res`: the booking."""
	billed = {kind: standing if stands else every
	          for kind, (standing, every) in once_of("fees", res.name, _fees_billed_of).items()}
	return sum(float(billed[kind]) if kind in billed else amount * (1 + tax / 100)
	           for kind, (amount, tax) in (("Cleaning Fee", _cleaning_fee(res)), ("Pet Charge", _pet_charge(res))))


def void_stay_lines(reservation: str, reason: str, outside: tuple | None = None) -> None:
	"""A stay that will not happen (cancelled, no-show) takes back the lines of
	its folios that are inside the booking's total, nights billed in advance
	too: a fee on that total already holds them, and with no fee the guest is
	owed what they paid, no more and no less. `outside` (check-in, check-out):
	a stay on other dates, the nights it no longer has (stay_lines)."""
	for line in stay_lines(reservation, outside):
		void_charge(line.folio, line.row, reason)


def _voucher_share(reservation) -> float:
	"""The share (0 to 1) the booking's voucher takes off the room and the meals
	of every one of its nights, as the quote does."""
	discount = float(reservation.discount_amount or 0)
	if discount <= 0:
		return 0.0
	sold = sum(float(r.rate or 0) + float(r.meal_amount or 0)
	           for r in reservation.held_night_rows()) if reservation.get("night_rates") else 0.0
	if not sold:  # booked before rates were locked: what it was quoted at
		snap = getattr(reservation, "quote_snapshot", None)
		try:
			data = (json.loads(snap) if isinstance(snap, str) else snap) or {}
			sold = float(data.get("room_total") or 0) + float(data.get("meal_total") or 0)
		except (ValueError, TypeError, AttributeError):
			sold = 0.0
	return min(1.0, discount / sold) if sold else 0.0


def voucher_on_new_nights(reservation) -> float:
	"""The share (0 to 1) the booking's voucher takes off a night whatever the
	others: its percentage. 0 for one of a fixed amount, which a longer stay
	does not make bigger."""
	if not reservation.get("voucher") or float(reservation.discount_amount or 0) <= 0:
		return 0.0
	v = frappe.db.get_value("Discount Voucher", reservation.voucher,
	                        ["discount_type", "value"], as_dict=True)
	return min(1.0, float(v.value or 0) / 100) if v and v.discount_type == "Percent" else 0.0


def _voucher_of_night(reservation, night, levy: float = 0.0, levy_gst: float = 0.0) -> dict:
	"""{(on the levy?, tax %): amount} the voucher takes off one night: its share
	of the room at the night's tax, of the meals at theirs, and of the `levy`
	posted for the night when that is a percentage of the room rate (a fixed or
	per-person levy does not follow the discount, as in the quote)."""
	from kamra.pricing import levy_is_percent
	share = _voucher_share(reservation)
	if not share:
		return {}
	row = locked_night(reservation, night)
	out = {(False, round(_nightly_gst(reservation, night), 2)):
	       _nightly_room_rate(reservation, night) * share}
	meal = float(row.meal_amount or 0) if row is not None and reservation.meal_plan else 0.0
	if meal:
		key = (False, round(float(_fnb_gst(reservation.property)), 2))
		out[key] = out.get(key, 0.0) + meal * share
	if levy and levy_is_percent(frappe.get_cached_doc("Property", reservation.property)):
		out[(True, round(levy_gst, 2))] = levy * share
	return out


def _voucher_posted(reservation_name: str) -> dict:
	"""What the folios of the stay hold of its voucher, by night:
	{night: {"folio", "parts": {(on the levy?, tax %): amount}}}. The night ''
	is the single line of a folio opened before it went night by night."""
	return once_of("voucher", reservation_name, _voucher_posted_of)


def _voucher_posted_of(names) -> dict:
	"""{stay: _voucher_posted} of these stays, read at once."""
	of: dict = {n: {} for n in names}
	for r in frappe.db.sql(
		"SELECT " + _STAY + """ AS stay, fc.stay_date, fc.description, fc.gst_rate, fc.amount, fc.parent
		FROM `tabFolio Charge` fc JOIN `tabFolio` f ON fc.parent = f.name """ + _BILLS_OF_STAYS + """
		WHERE """ + _OF_STAYS + " AND " + NOT_VOIDED + " AND " + VOUCHER_CHARGE + """
		ORDER BY f.creation, fc.idx
		""", {"names": tuple(names)}, as_dict=True):
		held = of[r.stay].setdefault(str(r.stay_date or ""), {"folio": r.parent, "parts": {}})
		key = ((r.description or "").startswith(VOUCHER_ON_LEVY), round(float(r.gst_rate or 0), 2))
		held["parts"][key] = held["parts"].get(key, 0.0) - float(r.amount or 0)
	return of


def _voucher_lines(reservation, night: str, want: dict, held: dict) -> list[dict]:
	"""The lines that take a night from what the folio holds of its voucher
	(`held`) to what the booking says (`want`), one per tax rate. 6 decimals: in
	cents the nights could miss the booking's total by one."""
	label = frappe.get_cached_value("Property", reservation.property, "room_levy_label")
	note = "" if not held else f": night of {night} corrected" if night else ": taken off night by night"
	out = []
	for on_levy, gst in sorted({*want, *held}):
		more = round(want.get((on_levy, gst), 0.0) - held.get((on_levy, gst), 0.0), 6)
		if abs(more) < 0.0001:
			continue
		text = VOUCHER_ON_LEVY + (label or "Room levy").lower() if on_levy else VOUCHER_LINE
		out.append({"night": night or None, "charge_type": "Discount", "amount": -more,
		            "gst_rate": gst, "description": text + note})
	return out


def sync_voucher(reservation) -> None:
	"""Bring the voucher's discount on the bill to what the booking says now, for
	every night already billed: after its dates, its price or its tax changed.
	A folio opened when the discount was one line for the whole stay gives that
	line back here, and its nights take theirs."""
	if reservation.status in ("Cancelled", "No Show"):
		return  # void_stay_lines
	posted = _voucher_posted(reservation.name)
	if not posted and not float(reservation.discount_amount or 0) > 0:
		return
	billed = charged_nights(reservation.name, 6)
	inside = {str(getdate(r.stay_date)) for r in reservation.get("night_rates") or []}
	lines = []
	for night in sorted({*billed, *posted}):
		held, n = posted.get(night) or {"parts": {}}, billed.get(night)
		if n and inside and night not in inside:
			continue  # billed in advance and given up since: the booking's total has no say in it
		want = _voucher_of_night(
			reservation, night, n["levy_base"],
			n["levy_tax"] / n["levy_base"] * 100 if n["levy_base"] else 0.0) if n else {}
		lines += [{**line, "folio": n["folio"] if n else held["folio"]}
		          for line in _voucher_lines(reservation, night, want, held["parts"])]
	if lines:
		post_rate_lines(reservation, lines)


# the one-time fees of a stay: {component of its quote: charge type of its line}
STAY_FEES = {"cleaning_fee": "Cleaning Fee", "pet_charge": "Pet Charge"}


def _post_cleaning_fee(reservation, folio_name: str):
	"""Post one-time cleaning fee from quote snapshot / property (ADR-008)."""
	_post_stay_fee(reservation, folio_name, "Cleaning Fee", "Cleaning fee",
	               _cleaning_fee(reservation))


def _cleaning_fee(reservation) -> tuple[float, float]:
	"""(amount before tax, tax %) of the stay's cleaning fee; 0 when it has none."""
	fallback = float(once(("cleaning fee", reservation.property), lambda: frappe.db.get_value(
		"Property", reservation.property, "cleaning_fee")) or 0)
	return _stay_fee(reservation, "cleaning_fee", fallback)


def _post_pet_charge(reservation, folio_name: str):
	"""Post the pet charge once per stay, at what the guest was quoted."""
	_post_stay_fee(reservation, folio_name, "Pet Charge",
	               f"Pets × {int(reservation.get('pets') or 0)}", _pet_charge(reservation))


def _pet_charge(reservation) -> tuple[float, float]:
	"""(amount before tax, tax %) of the stay's pet charge; 0 without pets."""
	pets = int(reservation.get("pets") or 0)
	if pets <= 0:
		return 0.0, 0.0
	from frappe.utils import date_diff

	from kamra.pricing import pet_charge_amount
	prop = frappe.get_cached_doc("Property", reservation.property)
	# a property that has since stopped taking pets must not block check-in;
	# the quoted line in the snapshot still posts
	fallback = float(pet_charge_amount(
		prop, pets,
		date_diff(reservation.check_out_date, reservation.check_in_date),
	)) if prop.get("pets_allowed") else 0.0
	return _stay_fee(reservation, "pet_charge", fallback)


def _fees_billed_of(names) -> dict:
	"""{stay: {kind of fee: (what its lines not voided add up to, all of them)}} (stay_fees_money), read at once."""
	out: dict = {n: {} for n in names}
	for name, kind, standing, every in frappe.db.sql(
			"SELECT " + _STAY + ", fc.charge_type, SUM(IF(" + NOT_VOIDED + """, fc.total, 0)), SUM(fc.total)
			   FROM `tabFolio Charge` fc JOIN `tabFolio` f ON fc.parent = f.name """ + _BILLS_OF_STAYS + """
			   WHERE fc.auto_posted = 1 AND IFNULL(fc.reversal_of, '') = '' AND fc.charge_type IN %(fees)s
			     AND """ + _OF_STAYS + " GROUP BY 1, fc.charge_type",
			{"names": tuple(names), "fees": tuple(STAY_FEES.values())}):
		out[name][kind] = (standing, every)
	return out


def stay_fees(reservation) -> list[tuple[float, float]]:
	"""The one-time fees the stay's folio bills besides its nights, as
	(amount before tax, tax %): the cleaning fee and the pet charge."""
	return [fee for fee in (_cleaning_fee(reservation), _pet_charge(reservation)) if fee[0] > 0]


def _stay_fee(reservation, component: str, fallback: float) -> tuple[float, float]:
	"""(amount, tax %) of a one-time stay fee, as in the booking's quote
	snapshot, so a later price change never re-bills the guest. Without a
	snapshot line it is `fallback`, untaxed. An app's tax rules may set the %, as
	on an extra (addon_tax): what is asked for before the bill opens is what it charges."""
	amount = 0.0
	tax_rate = 0.0
	snap = getattr(reservation, "quote_snapshot", None)
	if snap:
		try:
			data = json.loads(snap) if isinstance(snap, str) else snap
			for li in data.get("line_items") or []:
				if li.get("component") == component:
					amount = float(li.get("amount") or 0)
					tax = float(li.get("tax_amount") or 0)
					tax_rate = (tax / amount * 100) if amount else 0
					break
		except Exception:
			pass  # snapshot unreadable; fall back to the property's current fee
	if amount <= 0:
		amount = fallback
	if amount > 0:
		tax_rate = _booked_tax(reservation, STAY_FEES[component], STAY_FEES[component], tax_rate)
	return amount, tax_rate


def _post_stay_fee(reservation, folio_name: str, charge_type: str,
                   description: str, fee: tuple[float, float]):
	"""Post a one-time stay fee (_stay_fee). Idempotent per folio."""
	amount, tax_rate = fee
	if amount <= 0:
		return
	if once(("fee on", folio_name, charge_type), lambda: frappe.db.exists(
		"Folio Charge",
		{"parent": folio_name, "charge_type": charge_type, "auto_posted": 1},
	), of=("bill", folio_name)):
		return
	doc = bill_doc(folio_name)
	if doc.status == "Closed":
		return
	doc.append(
		"charges",
		{
			"posting_date": _business_date(doc.property),
			"charge_type": charge_type,
			"description": description,
			"qty": 1,
			"rate": amount,
			"amount": amount,
			"gst_rate": tax_rate,
			"auto_posted": 1,
		},
	)
	_recalculate(doc)
	from kamra.ledger import save_folio
	save_folio(doc)


def _post_addons(reservation, folio_name: str):
	"""Post booking-time add-ons (experiences) that haven't hit the folio
	yet. Idempotent via the row's posted flag."""
	pending = [a for a in reservation.get("addons") or [] if not a.posted]
	if not pending:
		return
	doc = bill_doc(folio_name)
	if doc.status == "Closed":
		return
	day = _business_date(doc.property)
	for a in pending:
		doc.append("charges", {
			"posting_date": day,
			"charge_type": "Misc",
			"reservation": reservation.name,
			"description": a.description or a.experience,
			"qty": a.qty or 1,
			"rate": a.rate,
			"amount": a.amount,
			"gst_rate": addon_tax(reservation, a, day),
			"auto_posted": 1,
		})
		frappe.db.set_value("Stay Addon", a.name, "posted", 1,
		                    update_modified=False)
		a.posted = 1
	_recalculate(doc)
	from kamra.ledger import save_folio
	save_folio(doc)


def open_group_folio(group_booking: str) -> str:
	"""Open (or return) the group's master folio - one consolidated bill
	for everything the company (or the main room) pays across all rooms of
	the group. It is anchored to the group's main room when one is set,
	else its first reservation, so invoicing and printing work unchanged."""
	existing = once(("group bill", group_booking), lambda: frappe.db.get_value(
		"Folio", {"group_booking": group_booking, "folio_type": "Group",
		          "status": "Open"}), of=("group", group_booking))
	if existing:
		return existing
	filters = {"group_booking": group_booking,
	           "status": ("not in", ("Cancelled", "No Show"))}
	master = frappe.db.get_value("Group Booking", group_booking,
	                             "master_reservation")
	if master:
		filters["name"] = master
	lead = frappe.get_all(
		"Reservation", filters=filters,
		fields=["name", "property", "guest"],
		order_by="creation asc", limit=1)
	if not lead and master:  # the main room was cancelled: first live room
		del filters["name"]
		lead = frappe.get_all(
			"Reservation", filters=filters,
			fields=["name", "property", "guest"],
			order_by="creation asc", limit=1)
	if not lead:
		frappe.throw(frappe._("Group {0} has no active reservations.").format(group_booking))
	lead = lead[0]
	folio = frappe.get_doc({
		"doctype": "Folio",
		"property": lead.property,
		"reservation": lead.name,
		"guest": lead.guest,
		"folio_type": "Group",
		"group_booking": group_booking,
		"status": "Open",
		"opened_on": now_datetime(),
	})
	_recalculate(folio)
	from kamra.ledger import save_sums
	if not save_sums(folio):
		folio.insert(ignore_permissions=True)
	return folio.name


def open_company_folio(reservation) -> str:
	"""Open (or return) the Company folio of a corporate stay."""
	existing = frappe.db.get_value(
		"Folio",
		{"reservation": reservation.name, "folio_type": "Company",
		 "status": "Open"},
	)
	if existing:
		return existing
	return split_folio(reservation.name, "Company")


# What a credit company pays when it has NO billing rules of its own - the
# property's `default_company_billing` setting. "Room" means the stay as sold:
# the room night, its meal plan, the levies on it, early/late fees, the
# cleaning fee, the extra beds agreed on it and any discount against it.
# Alcohol is filtered out before any of this (target_folio), so no option can
# bill liquor to a company.
_ROOM_CHARGES = frozenset({
	"Room", "Meal Plan", "Room Levy", "Early Check-in", "Late Checkout", "Early Departure",
	"Cleaning Fee", "Extra Guests", "Discount", "Rate Adjustment",
})
# Of those, what a platform that collected the booking was paid for: an early
# arrival or a late departure is the hotel's own charge, never in its price.
_PLATFORM_PAID = _ROOM_CHARGES - {"Early Check-in", "Late Checkout"}
COMPANY_BILLING_DEFAULTS = {
	"Room and F&B (liquor to guest)": _ROOM_CHARGES | {"Food & Beverage"},
	"Room only": _ROOM_CHARGES,
	"Everything except liquor": None,  # every charge type
	"Nothing (guest pays unless rules say so)": frozenset(),
}
DEFAULT_COMPANY_BILLING = "Room and F&B (liquor to guest)"


def default_company_billing(property: str | None) -> str:
	from kamra.settings import get_setting
	value = get_setting(property, "default_company_billing")
	return value if value in COMPANY_BILLING_DEFAULTS else DEFAULT_COMPANY_BILLING


def _company_pays(company: str, charge_type: str,
                  property: str | None = None) -> bool:
	"""Does the company pay this charge type? Its own billing rules decide
	when it has any. A credit company with none falls back to the
	property's default; a company without credit pays nothing by default."""
	rules = once(("billing rules", company), lambda: frappe.get_all(
		"Company Billing Rule",
		filters={"parent": company},
		fields=["charge_type", "pay_by"]))
	if rules:
		return any(r.charge_type == charge_type and r.pay_by == "Company"
		           for r in rules)
	if not once(("credit", company), lambda: frappe.db.get_value("Corporate Account", company, "credit_allowed")):
		return False
	covered = COMPANY_BILLING_DEFAULTS[default_company_billing(property)]
	return covered is None or charge_type in covered


def own_company_pays(reservation, charge_type: str) -> bool:
	"""Does a charge of this stay go to its own company? As its rules say, but never
	what a platform was paid for: that is paid, on the guest's folio with its payment."""
	from kamra.channel_payments import paid_there
	if not reservation.get("company") or (charge_type in _PLATFORM_PAID and paid_there(reservation)):
		return False
	return _company_pays(reservation.company, charge_type, reservation.get("property"))


def paid_for_group(reservation: str, counted: float | None = None) -> float:
	"""What came in on a room's own guest bill and was passed on to its group's (group_money._move): its guest paid it
	too, and that bill no longer counts it. Only once in house: before, its part of the group's money is told apart.
	`counted`: what its figures say it paid (api.stay_account). For the last room of a group, they count what is over on
	its bill as the group's already: until its check-out passes it on, that is what its bill holds beyond them."""
	res = frappe.db.get_value("Reservation", reservation, ["status", "group_booking", "ota_collect"], as_dict=True)
	if not res or res.status not in ("Checked In", "Checked Out"):
		return 0.0
	passed = frappe.db.sql("""SELECT -SUM(p.amount) FROM `tabFolio` f
		JOIN `tabFolio Payment` p ON p.parent = f.name AND p.parenttype = 'Folio'
		JOIN `tabFolio` g ON p.reference = CONCAT(%s, ' ', g.name) AND g.folio_type = 'Group'
		WHERE f.reservation = %s AND f.folio_type = 'Guest' """, (ADVANCE_TO, reservation))[0][0]
	waits = 0.0
	if counted is not None and res.status == "Checked In" and res.group_booking and res.ota_collect != "Virtual card":
		holds = frappe.db.sql("""SELECT SUM(payments_total) FROM `tabFolio`
			WHERE reservation = %s AND folio_type = 'Guest' """, reservation)[0][0]
		waits = max(0.0, float(holds or 0) - float(counted))
	return max(0.0, round(float(passed or 0) + waits, 2))


def paid_by_group(reservation, charge_type: str = "Room") -> bool:
	"""Does a charge of this stay go on its group's bill? (see target_folio)"""
	group = reservation.get("group_booking")
	if not group:
		return False
	g = once(("payer", group), lambda: frappe.db.get_value("Group Booking", group, [
		"company", "master_reservation", "master_pays", "bill_pays_rooms"], as_dict=True))
	from kamra.channel_payments import paid_there
	if charge_type in _ROOM_CHARGES and paid_there(reservation):
		return False  # paid to the platform: nobody else pays them
	company = reservation.get("company")
	if g.company and _company_pays(g.company, charge_type, reservation.get("property")):
		return True
	if reservation.get("pays_own_charges"):
		return False
	if g.master_reservation:
		covered = COMPANY_BILLING_DEFAULTS.get(g.master_pays, frozenset())
		return covered is None or charge_type in covered
	if not g.bill_pays_rooms or charge_type not in _ROOM_CHARGES:
		return False
	return not (company and _company_pays(company, charge_type, reservation.get("property")))


def company_takes(name: str | None) -> float:
	"""What of a booking's total (amount_after_tax) the stay's own company takes on
	credit, as target_folio routes its lines: the rest, its guest pays (the meals or
	the extra guests its rules leave out, and the fees of the guest's folio); and its
	group's company, of the meals or the extra guests that go on the group's bill. 0 when
	none has credit, or the group's bill or a platform pays the room."""
	from kamra.channel_payments import paid_there
	row = frappe.db.get_value("Reservation", name, [
		"company", "property", "group_booking", "pays_own_charges", "ota_collect", "channel", "ota_sent"],
		as_dict=True) if name else None
	if not row or paid_there(row) or paid_by_group(row):
		return 0.0
	its, group = (c if c and frappe.db.get_value("Corporate Account", c, "credit_allowed") else None for c in (
		row.company, row.group_booking and frappe.db.get_value("Group Booking", row.group_booking, "company")))
	if not (its or group):
		return 0.0
	room, meals, extra = (bool(who) and _company_pays(who, kind, row.property) for kind, who in (
		(kind, group if paid_by_group(row, kind) else its) for kind in ("Room", "Meal Plan", "Extra Guests")))
	if not (room or meals or extra):
		return 0.0
	parts = booking_parts(stay_doc(name))
	taken = (parts["Room"] if room else 0.0) + (parts["Meal Plan"] if meals else 0.0) + (
		parts["Extra Guests"] if extra else 0.0)
	return round(min(sum(parts.values()), max(0.0, taken)), 2)


# SQL on `tabFolio Charge` fc and its `tabFolio` f: a line of this stay, on any bill
# SQL on `tabFolio Charge` fc JOIN `tabFolio` f: the stay a line is of, its own booking or, with none, its folio's; the
# lines of these stays (`names`), and the bills they are on, so only those are looked at, not every line there ever was
_STAY = "COALESCE(NULLIF(fc.reservation, ''), f.reservation)"
_OF_STAYS = "(fc.reservation IN %(names)s OR (IFNULL(fc.reservation, '') = '' AND f.reservation IN %(names)s))"
_BILLS_OF_STAYS = """JOIN (SELECT parent AS bill FROM `tabFolio Charge` WHERE reservation IN %(names)s
	UNION SELECT name FROM `tabFolio` WHERE reservation IN %(names)s) b ON b.bill = fc.parent"""


def booking_parts(res, to_come: bool = False) -> dict[str, float]:
	"""What a booking costs (amount_after_tax and beyond_total) by what its lines are:
	the meals, the extra guests, the fees of the guest's folio and, as "Room", the
	rest. `to_come`: only what is on no bill yet."""
	date, end = getdate(res.check_in_date), getdate(res.check_out_date)
	nights = [getdate(add_days(date, n)) for n in range(max(1, (end - date).days))]  # day use: its one date
	meals, extra = nights, nights
	if to_come:
		since = carried_forward_until(res.name)
		nights = [n for n in nights if not since or n >= since]
		posted = once_of("posted", res.name, _posted_of)  # as _charge_posted reads them
		rooms, meals, extra = ([n for n in nights if (kind, str(n)) not in posted]
		                       for kind in ("Room", "Meal Plan", "Extra Guests"))
	out = {"Meal Plan": sum(_meal_net(res, n) for n in meals) * (1 + float(_fnb_gst(res.property)) / 100),
	       "Extra Guests": 0.0, "Fees": 0.0}
	if float(res.get("over_capacity_charge") or 0) > 0:
		for night in extra:
			gst = _nightly_gst(res, night)
			out["Extra Guests"] += _extra_guests_net(res, gst) * (1 + gst / 100)
	total = float(res.amount_after_tax or 0) + beyond_total(res, stands=not to_come)
	if to_come:
		total -= float(once_of("billed of total", res.name, _billed_of_total_of) or 0)
	# the guest's folio takes them when it is opened
	if not to_come or not _guest_folio_of(res.name):
		out["Fees"] = sum(amount * (1 + tax / 100) for amount, tax in stay_fees(res))
	out["Room"] = total - sum(out.values()) if not to_come or rooms else 0.0
	return out


def _posted_of(names) -> dict:
	"""{stay: {(kind of charge, day)}}: what the audit or the check-out posted already for each day, on any bill."""
	out: dict = {n: set() for n in names}
	for name, kind, day in frappe.db.sql(
			"SELECT DISTINCT " + _STAY + """, fc.charge_type, fc.posting_date FROM `tabFolio Charge` fc
			   JOIN `tabFolio` f ON fc.parent = f.name """ + _BILLS_OF_STAYS + """
			   WHERE fc.stay_date IS NULL AND fc.auto_posted = 1 AND """ + NOT_VOIDED + " AND " + _OF_STAYS,
			{"names": tuple(names)}):
		out[name].add((kind, str(day)))
	return out


def _billed_of_total_of(names) -> dict:
	"""{stay: what its bills have of its booking's total (BILLED_OF_TOTAL)}, read at once."""
	return {**dict.fromkeys(names), **dict(frappe.db.sql(
		"SELECT " + _STAY + """, SUM(fc.total) FROM `tabFolio Charge` fc JOIN `tabFolio` f ON fc.parent = f.name
		   """ + _BILLS_OF_STAYS + " WHERE " + _OF_STAYS + " AND " + BILLED_OF_TOTAL + " GROUP BY 1",
		{"names": tuple(names)}))}


def to_come_by_bill(res) -> dict[str, float]:
	"""What of a stay is still to bill, by the bill it goes on as target_folio routes
	it: {"Guest": its guest's own folio, "Group": its group's, "Company": its company's};
	and of the group's, what the group's company pays by its rules ("its company's")."""
	out = {"Guest": 0.0, "Group": 0.0, "Company": 0.0, "its company's": 0.0}
	if res.status == "Checked Out":
		return out
	its_company = res.get("group_booking") and once(("group company", res.group_booking), lambda: frappe.db.get_value(
		"Group Booking", res.group_booking, "company"))
	for kind, amount in booking_parts(res, to_come=True).items():
		if not amount:
			continue
		bill = "Guest" if kind == "Fees" else "Group" if paid_by_group(res, kind) else \
			"Company" if own_company_pays(res, kind) else "Guest"
		out[bill] += amount
		if bill == "Group" and its_company and _company_pays(its_company, kind, res.property):
			out["its company's"] += amount
	return out


def target_folio(reservation, charge_type: str, is_alcohol: int = 0) -> str:
	"""Route a charge to the right folio of the stay.

	Group stays route company-payable charge types to the ONE group
	master folio (company pays the stay for every room, each guest pays
	their own extras). Individual corporate stays route to the stay's
	Company folio. The company's billing rules pick the charge types; a
	credit company with no rules uses the property's default
	(`default_company_billing`). Alcohol never bills to a company -
	Indian corporates won't settle it and most travel policies prohibit it.

	A group with a main room (`master_reservation`) and no paying company
	routes what `master_pays` covers to the same master folio, unless the
	room opted out (`pays_own_charges`). Alcohol stays with the guest.
	With no one who pays, the group's bill does once money was taken on it
	(`bill_pays_rooms`, kamra.group_deposit). What a platform was paid for stays
	with its payment, on the guest's folio (own_company_pays, paid_by_group).
	"""
	if not is_alcohol:
		if paid_by_group(reservation, charge_type):
			return open_group_folio(reservation.group_booking)
		if own_company_pays(reservation, charge_type):
			return open_company_folio(reservation)
	return open_folio(reservation)


def _charge_posted(reservation_name: str, charge_type: str, date: str) -> bool:
	"""Has this charge type already been posted for this date on ANY folio
	of the stay? Routing can land a member's room night on the GROUP
	master (anchored to the lead reservation), so we match on the line's
	own provenance first and fall back to the folio's reservation for
	lines predating the provenance field. Only automated lines count: a
	charge the desk posted by hand (an extra bed asked for at check-in) is
	not the night's own posting and must not suppress it, nor must the
	correction of another night posted that day (it carries a stay_date)."""
	return (charge_type, str(date)) in once_of("posted", reservation_name, _posted_of)


def _room_gst(reservation) -> float:
	"""Effective GST for this reservation's first night. Slab-aware."""
	from kamra.pricing import room_gst_rate

	locked = locked_night(reservation, reservation.check_in_date)
	if locked is not None:
		return float(locked.gst_rate or 0)

	rt = _room_type_of(reservation)
	rate = Decimal(str(_nightly_room_rate(reservation, reservation.check_in_date)))
	return float(room_gst_rate(reservation.property, rt, rate))


def locked_night(reservation, date):
	"""The rate confirmed for this night at booking (Reservation Night
	Rate), or None for a stay booked before rates were locked."""
	key = str(getdate(date))
	for row in reservation.get("night_rates") or []:
		if str(row.stay_date) == key:
			return row
	return None


def _nightly_room_rate(reservation, date) -> float:
	"""Taxable nightly rate as the guest was quoted it.

	A booking carries its confirmed nightly rates (`night_rates`, locked
	from the quote that priced it - demand premium included), and the folio
	bills exactly those: a later season, rate change or a drop in occupancy
	never re-prices a confirmed stay. Stays booked before rates were locked
	fall back to pricing the night now: seasons applied, tax backed out when
	the property configures tax-inclusive pricing, and the booking's rate
	plan applied the way pricing.quote applies it."""
	locked = locked_night(reservation, date)
	if locked is not None:
		return float(locked.rate or 0)
	rate = _plan_free_night_rate(reservation, date)
	plan = reservation.get("rate_plan")
	if plan:
		rate *= _rate_plan_factor(reservation, plan)
	return float(rate)


def _day_use_room_charge(reservation, date) -> tuple[float, float, str] | None:
	"""Taxable amount, GST rate and label for an hourly/block day-use stay.

	Uses elapsed hours from planned check-in to now (checkout), rounded by
	the property's day-use overstay rule. Returns None for overnight stays
	and for Nightly day-use plans (those keep the locked one-night rate)."""
	from kamra.day_use import (
		billable_units,
		overstay_rule,
		plan_billing,
		reservation_slot_hours,
	)
	from kamra.pricing import room_net_rate

	if not getattr(reservation, "is_day_use", 0):
		return None
	plan = plan_billing(reservation.get("rate_plan"))
	if not plan:
		return None
	elapsed, planned = reservation_slot_hours(reservation)
	units = billable_units(
		elapsed, plan,
		overstay=overstay_rule(reservation.property),
		planned_hours=planned,
	)
	if units["full_day"]:
		# Overstay past planned ETD under "Full day": one card night.
		amount = float(_plan_free_night_rate(reservation, date))
		return amount, _nightly_gst(reservation, date), "day use · full day"
	gross = Decimal(str(units["amount"]))
	rt = _room_type_of(reservation)
	net, gst_rate = room_net_rate(reservation.property, rt, gross,
	                              _over_cap_night(reservation))
	gst, amount = float(gst_rate), float(net)
	if plan["billing_basis"] == "Hourly":
		label = f"day use · {units['hours']:g} h"
	else:
		label = (f"day use · {units['units']:g} × "
		         f"{plan['block_hours']:g}h")
	return amount, gst, label


def _rate_plan_factor(reservation, plan) -> Decimal:
	"""The stay's rate-plan factor, worked out once per loaded reservation:
	a plan that adds or fixes an amount works on the whole stay's total, so
	every night of the stay has to be priced to find one night's share."""
	from kamra.pricing import rate_plan_factor

	key = (plan, str(reservation.check_in_date), str(reservation.check_out_date),
	       reservation.adults, reservation.billable_children(), reservation.room_type,
	       reservation.get("over_capacity_charge"))
	flags = getattr(reservation, "flags", None)
	cache = flags.get("_kamra_plan_factor") if flags is not None else None
	if cache and cache[0] == key:
		return cache[1]
	start = getdate(reservation.check_in_date)
	nights = max((getdate(reservation.check_out_date) - start).days, 1)
	total = sum((_plan_free_night_rate(reservation, add_days(start, i))
	             for i in range(nights)), Decimal(0))
	factor = rate_plan_factor(plan, total)
	if flags is not None:
		flags["_kamra_plan_factor"] = (key, factor)
	return factor


def _plan_free_night_rate(reservation, date) -> Decimal:
	"""One night before the rate plan - the per-night step of pricing.quote."""
	from kamra.pricing import (
		occupancy_rate,
		room_net_rate,
		season_adjust,
		small_group_allows_stay,
	)

	rt = _room_type_of(reservation)
	base = occupancy_rate(
		rt, reservation.adults, reservation.billable_children(), date,
		allow_small_group=small_group_allows_stay(
			rt, reservation.check_in_date, reservation.check_out_date))
	rate = season_adjust(reservation.property, date, base,
	                     reservation.room_type, adults=reservation.adults,
	                     children=reservation.billable_children())
	rate, _gst = room_net_rate(reservation.property, rt, rate,
	                           _over_cap_night(reservation))
	return rate


def _over_cap_night(reservation) -> Decimal:
	"""The night's agreed extra-bed amount. It bills as its own line, but the
	slab reads the whole night's tariff, so it has to be in hand wherever the
	room's tax rate is worked out - matching pricing.quote."""
	return Decimal(str(reservation.get("over_capacity_charge") or 0))


def _over_cap_tax_included(reservation) -> bool | None:
	"""Whether the booking's own quote read its extra-guest charge with the tax
	inside, so a later change of the setting bills what was quoted. None when no
	quote says (an imported booking): the setting decides."""
	snapshot = frappe.parse_json(reservation.get("quote_snapshot") or "{}")
	for item in snapshot.get("line_items") or []:
		if item.get("component") == "over_capacity":
			return item.get("is_tax_inclusive")
	return None


def _room_type_of(reservation):
	"""Its room type's document, read once a list (reads.once) and not again for every night of every stay: only read."""
	return once(("room type", reservation.room_type), lambda: frappe.get_doc("Room Type", reservation.room_type))


def _nightly_gst(reservation, date) -> float:
	locked = locked_night(reservation, date)
	if locked is not None:
		return float(locked.gst_rate or 0)
	from kamra.pricing import (
		occupancy_rate,
		room_net_rate,
		season_adjust,
		small_group_allows_stay,
	)

	rt = _room_type_of(reservation)
	base = occupancy_rate(
		rt, reservation.adults, reservation.billable_children(), date,
		allow_small_group=small_group_allows_stay(
			rt, reservation.check_in_date, reservation.check_out_date))
	gross = season_adjust(reservation.property, date, base,
	                      reservation.room_type, adults=reservation.adults,
	                      children=reservation.billable_children())
	_net, gst = room_net_rate(reservation.property, rt, gross,
	                          _over_cap_night(reservation))
	return float(gst)


def _append_charge(folios, reservation, charge_type, line, is_alcohol=0):
	"""Append a line to the routed folio, reusing loaded docs so a multi-
	night posting run saves each folio once."""
	name = target_folio(reservation, charge_type, is_alcohol)
	if name not in folios:
		folios[name] = bill_doc(name)
	folios[name].append("charges", line)


def bill_doc(name: str):
	"""A folio to post on. In a trial of which only the bills' sums are read (reads.trial), as this list read it with
	every bill of its stays, and with its lines as they are in the database: ledger.save_sums writes only what changes."""
	from kamra.reads import memory, only_sums
	if not only_sums():
		return frappe.get_doc("Folio", name)
	now = memory()
	row, lines = (now.docs.bill(name) if now and now.docs and ("bill", name) not in now.changed else None) or bills_of(
		[name])[name]
	doc = frappe.get_doc({**row, "doctype": "Folio", **{f: [dict(c) for c in rows] for f, rows in lines.items()}})
	doc.flags.for_update = False  # as frappe.get_doc("Folio", name) leaves it
	doc.flags.lines_were = lines
	return doc


def bills_of(names) -> dict:
	"""{folio: (its row, {its table: its lines})} of these folios, read at once, as frappe.get_doc reads each."""
	from frappe.model.utils import is_virtual_doctype
	names = tuple(names)
	rows = frappe.db.sql("SELECT * FROM `tabFolio` WHERE `name` IN %s", (names,), as_dict=True)
	tables = [(d.fieldname, d.options) for d in frappe.get_meta("Folio").get_table_fields() if not is_virtual_doctype(d.options)]
	out = {r.name: (r, {f: [] for f, _ in tables}) for r in rows}
	for field, child in tables:
		for c in frappe.db.sql(
				f"""SELECT * FROM `tab{child}` WHERE `parent` IN %s AND `parenttype` = 'Folio' AND `parentfield` = %s
				    ORDER BY `parent`, `idx` ASC""", (names, field), as_dict=True):
			if c.parent in out:
				out[c.parent][1][field].append(c)
	return out


def vouchers_by_night(property: str, start, end) -> dict[str, float]:
	"""What discount lines take off the nights start..end, per date (negative),
	the same in every report. A night's own line (`stay_date`) counts on its
	night, also when it was corrected later; the void of one, on the date of the
	void, as the void of the night itself does. A line for the whole stay (a bill
	opened before the voucher went night by night, a discount given by hand) may
	be weeks older than the stay: each night posted takes its part, the line over
	the stay's nights. One with no booking behind it counts on its own date."""
	rows = frappe.db.sql(
		"""
		SELECT night.posting_date AS date, SUM(off.amount / GREATEST(off.nights, 1)) AS amount
		FROM (
			SELECT DISTINCT COALESCE(NULLIF(fc.reservation, ''), f.reservation) AS res, fc.posting_date
			FROM `tabFolio Charge` fc JOIN `tabFolio` f ON fc.parent = f.name
			WHERE f.property = %(p)s AND fc.charge_type = 'Room'
			  AND fc.posting_date BETWEEN %(s)s AND %(e)s AND """ + STANDS_ON_ITS_DATE + """
		) night
		JOIN (""" + _DISCOUNT_OF_STAYS + """
			GROUP BY r.name) off ON off.res = night.res
		GROUP BY night.posting_date
		UNION ALL
		SELECT """ + _DISCOUNT_DATE + """ AS date, SUM(fc.amount) AS amount
		FROM `tabFolio Charge` fc JOIN `tabFolio` f ON fc.parent = f.name
		WHERE f.property = %(p)s AND fc.charge_type = 'Discount' AND fc.stay_date IS NOT NULL
		  AND """ + _DISCOUNT_DATE + """ BETWEEN %(s)s AND %(e)s
		GROUP BY """ + _DISCOUNT_DATE + """
		UNION ALL
		SELECT fc.posting_date AS date, SUM(fc.amount) AS amount
		FROM `tabFolio Charge` fc JOIN `tabFolio` f ON fc.parent = f.name
		WHERE f.property = %(p)s AND fc.charge_type = 'Discount' AND fc.stay_date IS NULL
		  AND fc.posting_date BETWEEN %(s)s AND %(e)s
		  AND COALESCE(NULLIF(fc.reservation, ''), f.reservation, '') = ''
		GROUP BY fc.posting_date
		""", {"p": property, "s": str(start), "e": str(end)}, as_dict=True)
	out: dict[str, float] = {}
	for r in rows:
		out[str(r.date)] = out.get(str(r.date), 0.0) + float(r.amount or 0)
	return out


# SQL on `tabFolio Charge` fc: the date a night's own discount line counts on
_DISCOUNT_DATE = "IF(IFNULL(fc.reversal_of, '') = '', fc.stay_date, fc.posting_date)"

# SQL: the stays of a property with discount lines of no night in particular,
# those lines added up (a voided one nets to zero) and the stay's nights. The
# caller may narrow the lines, and groups by r.name.
_DISCOUNT_OF_STAYS = """
	SELECT r.name AS res, DATEDIFF(r.check_out_date, r.check_in_date) AS nights,
	       SUM(fc.amount) AS amount
	FROM `tabFolio Charge` fc JOIN `tabFolio` f ON fc.parent = f.name
	JOIN `tabReservation` r ON r.name = COALESCE(NULLIF(fc.reservation, ''), f.reservation)
	WHERE f.property = %(p)s AND fc.charge_type = 'Discount' AND fc.stay_date IS NULL
"""


def nights_to_post(property: str, date) -> tuple[int, float]:
	"""(rooms, room revenue) of the guests in house on `date` whose night is
	not on a bill yet: what the night audit will post for them, less the
	night's voucher (post_room_night gives back a line for the whole stay and
	each night takes its own) and its part of any other discount."""
	date = str(getdate(date))
	names = frappe.db.sql(
		"""
		SELECT r.name FROM `tabReservation` r
		WHERE r.property = %(p)s AND r.status = 'Checked In' AND r.check_in_date <= %(d)s
		  AND (r.check_out_date > %(d)s OR r.check_in_date = r.check_out_date AND r.check_in_date = %(d)s)
		  AND NOT EXISTS (
			SELECT 1 FROM `tabFolio Charge` fc JOIN `tabFolio` f ON fc.parent = f.name
			WHERE f.property = %(p)s AND fc.charge_type = 'Room' AND fc.posting_date = %(d)s
			  AND COALESCE(NULLIF(fc.reservation, ''), f.reservation) = r.name
			  AND """ + STANDS_ON_ITS_DATE + """)
		""", {"p": property, "d": date}, as_list=True)
	if not names:
		return 0, 0.0
	off = {r.res: float(r.amount or 0) / max(int(r.nights or 0), 1) for r in frappe.db.sql(
		_DISCOUNT_OF_STAYS + " AND NOT " + VOUCHER_OR_ITS_VOID + " GROUP BY r.name",
		{"p": property}, as_dict=True)}
	revenue = 0.0
	for (name,) in names:
		res = frappe.get_doc("Reservation", name)
		day_use = _day_use_room_charge(res, date)
		revenue += (float(day_use[0]) if day_use else _nightly_room_rate(res, date)) + off.get(name, 0.0)
		if float(res.discount_amount or 0) > 0:
			held = _voucher_posted(name).get(date) or {"parts": {}}
			revenue -= sum(_voucher_of_night(res, date).values()) - sum(held["parts"].values())
	return len(names), revenue


def night_text(reservation) -> str:
	"""What a night's line says on the bill, in the bill's language, with the
	room type as the desk names it: «Habitación 107 · Triple»."""
	from kamra.notifications import in_desk_language

	room_no = (reservation.room or "").split("-")[-1]
	kind = (frappe.get_cached_value("Room Type", reservation.room_type, "room_type_name")
	        or (reservation.room_type or "").split("-")[-1])
	return in_desk_language(reservation.property,
	                        lambda: f"{frappe._('Room {0}').format(room_no)} · {kind}")


# the lines of the policy fees (post_policy_fee), written in the bill's
# language (fee_label): a country's app that finds them by how they start
# knows the English and its own desk language
CANCELLATION_FEE = "Cancellation fee ({0})"
NO_SHOW_FEE = "No-show charge ({0})"


def fee_label(property: str, label: str, basis: str) -> str:
	"""A policy fee's line in the bill's language: «Cargo por cancelación
	(toda la estadía)». `label` is CANCELLATION_FEE or NO_SHOW_FEE; `basis`
	the policy's ("First Night", "Full Stay", "50% of stay")."""
	import re

	from kamra.notifications import in_desk_language

	def say():
		share = re.fullmatch(r"([\d.]+)% of stay", basis or "")
		if share:
			what = frappe._("{0}% of stay").format(_share_text(property, share.group(1)))
		else:  # inside the line, as a basis: «(toda la estadía)»; in English as the policy says it
			what = frappe._(basis, context="fee basis")
		return frappe._(label).format(what)
	return in_desk_language(property, say)


def _share_text(property: str, number: str) -> str:
	"""A policy's share of the stay with the property's decimal mark: 33,33."""
	from kamra.localization import money_locale

	try:
		from babel.numbers import format_decimal

		return format_decimal(float(number), locale=(money_locale(property) or "en").replace("-", "_"))
	except Exception:
		return number


def post_room_night(reservation, date, folios=None) -> bool:
	"""Post one night's room (and meal plan) charge, routed by the
	company's billing rules. Skips dates already posted - safe to call
	from both audit and checkout. Pass `folios` (a dict) to batch saves
	across nights; when omitted the touched folios save immediately."""
	date = str(date)
	own_batch = folios is None
	if own_batch:
		folios = {}
		sync_voucher(reservation)
	posted = False

	if not _charge_posted(reservation.name, "Room", date):
		day_use = _day_use_room_charge(reservation, date)
		if day_use:
			night_rate, gst_rate, du_label = day_use
			desc = f"{night_text(reservation)} · {du_label}"
		else:
			night_rate = _nightly_room_rate(reservation, date)
			gst_rate = _nightly_gst(reservation, date)
			desc = (night_text(reservation)
			        + (" · day use" if getattr(reservation, "is_day_use", 0) else ""))
		_append_charge(folios, reservation, "Room", {
			"posting_date": date,
			"charge_type": "Room",
			"reservation": reservation.name,
			"description": desc,
			"qty": 1,
			"rate": night_rate,
			"amount": night_rate,
			"gst_rate": gst_rate,
			"auto_posted": 1,
		})
		posted = True
		levy = _post_room_levy(folios, reservation, date, night_rate)
		if float(reservation.discount_amount or 0) > 0:
			held = _voucher_posted(reservation.name).get(date) or {"parts": {}}
			for line in _voucher_lines(reservation, date, _voucher_of_night(
					reservation, date, *levy), held["parts"]):
				_append_charge(folios, reservation, "Room", {
					"posting_date": date,
					"stay_date": line["night"],
					"charge_type": "Discount",
					"reservation": reservation.name,
					"description": line["description"],
					"qty": 1,
					"rate": line["amount"],
					"amount": line["amount"],
					"gst_rate": line["gst_rate"],
					"auto_posted": 1,
				})

	# Its own charge type, not the shared Misc bucket: dedupe is by type and
	# date, so a sundry the desk had already typed as Misc that day would
	# otherwise make the night's extra-bed charge look posted and skip it.
	over_cap = float(reservation.get("over_capacity_charge") or 0)
	if over_cap > 0 and not _charge_posted(
			reservation.name, "Extra Guests", date):
		guests = int(reservation.get("over_capacity_guests") or 0)
		gst_rate = _nightly_gst(reservation, date)
		net = _extra_guests_net(reservation, gst_rate)
		_append_charge(folios, reservation, "Extra Guests", {
			"posting_date": date,
			"charge_type": "Extra Guests",
			"reservation": reservation.name,
			"description": (f"{guests} extra guests by arrangement"
			                if guests else "Extra guests by arrangement"),
			"qty": 1,
			"rate": net,
			"amount": net,
			"gst_rate": gst_rate,
			"auto_posted": 1,
		})
		posted = True

	if reservation.meal_plan and not _charge_posted(
			reservation.name, "Meal Plan", date):
		mp = frappe.get_doc("Meal Plan", reservation.meal_plan)
		meal_amount = _meal_net(reservation, date)
		if meal_amount:
			_append_charge(folios, reservation, "Meal Plan", {
				"posting_date": date,
				"charge_type": "Meal Plan",
				"reservation": reservation.name,
				"description": f"{mp.label or mp.code} × {reservation.adults} adult(s)",
				"qty": 1,
				"rate": meal_amount,
				"amount": meal_amount,
				"gst_rate": _fnb_gst(reservation.property),
				"auto_posted": 1,
			})

	if own_batch:
		save_folios(folios)
		pay_nights_from_advances(reservation)
	return posted


def _meal_net(reservation, date) -> float:
	"""One night of the stay's meal plan, before its tax; 0 without one."""
	if not reservation.meal_plan:
		return 0.0
	locked = locked_night(reservation, date)
	if locked is not None:
		return float(locked.meal_amount or 0)
	from kamra.pricing import meal_night_net
	return round(float(meal_night_net(
		reservation.property, frappe.get_doc("Meal Plan", reservation.meal_plan),
		reservation.adults or 1, reservation.billable_children())), 6)


def _extra_guests_net(reservation, gst_rate: float) -> float:
	"""One night of the agreed extra-guest charge, before its tax."""
	from kamra.pricing import over_capacity_net
	return round(float(over_capacity_net(
		reservation.property, float(reservation.get("over_capacity_charge") or 0), gst_rate,
		_over_cap_tax_included(reservation))), 6)


def _post_room_levy(folios, reservation, date, night_rate) -> tuple[float, float]:
	"""The property's per-night levy on the room rate (municipality fee,
	city / tourism tax) - its own line so the invoice shows it and the
	ledger books it apart from room revenue. Returns the (amount, tax %) the
	night carries, (0, 0) without a levy."""
	from frappe.utils import date_diff

	from kamra.pricing import fixed_levy_night, levy_digits, levy_is_percent, levy_people
	if reservation.get("levy_exempt"):
		return 0.0, 0.0  # quoted without it, a % levy as much as a fixed one
	prop = frappe.get_cached_doc("Property", reservation.property)
	label = prop.get("room_levy_label") or "Room levy"
	if levy_is_percent(prop):
		pct = float(prop.get("room_levy_percent") or 0)
		if not pct or not night_rate:
			return 0.0, 0.0
		# whole cents, unless the levy is inside the displayed price: then it has
		# to add back to that price exactly
		levy = round(float(night_rate) * pct / 100, levy_digits(reservation.property))
		desc = f"{label} {pct:g}%"
	else:
		cap = int(prop.get("room_levy_max_nights") or 0)
		if cap > 0 and date_diff(date, reservation.check_in_date) >= cap:
			return 0.0, 0.0  # past the nights the city taxes
		children = reservation.billable_children()  # as the quote counts them
		free = reservation.levy_free_children()  # over the exempt age only
		levy = round(float(fixed_levy_night(
			prop, reservation.adults, children, False, reservation.room_type, free)), 2)
		desc = label
		if prop.get("room_levy_basis") == "Per person per night":
			desc = f"{label} × {levy_people(prop, reservation.adults, children, free)}"
	taxable = prop.get("room_levy_taxable")
	gst_rate = _nightly_gst(reservation, date) if int(1 if taxable is None else taxable) else 0.0
	if levy and not _charge_posted(reservation.name, "Room Levy", date):
		_append_charge(folios, reservation, "Room Levy", {
			"posting_date": date,
			"charge_type": "Room Levy",
			"reservation": reservation.name,
			"description": desc,
			"qty": 1,
			"rate": levy,
			"amount": levy,
			"gst_rate": gst_rate,
			"auto_posted": 1,
		})
	return levy, gst_rate


def posted_levy_lines(reservation_name: str) -> list:
	"""The stay's Room Levy lines still standing: [{folio, row, amount, status}]."""
	return frappe.db.sql(
		"""
		SELECT fc.parent AS folio, fc.name AS row, fc.amount, f.status
		FROM `tabFolio Charge` fc
		JOIN `tabFolio` f ON fc.parent = f.name
		WHERE fc.charge_type = 'Room Levy' AND """ + NOT_VOIDED + """
		  AND (fc.reservation = %(res)s
		       OR (IFNULL(fc.reservation, '') = '' AND f.reservation = %(res)s))
		""", {"res": reservation_name}, as_dict=True)


def post_missing_levy(reservation) -> int:
	"""Post the levy on every night already charged without one (the stay was
	exempt when it was billed and no longer is). Call with the stay's
	`levy_exempt` already off. Returns the lines posted."""
	folios: dict = {}
	before = len(posted_levy_lines(reservation.name))
	for night, n in charged_nights(reservation.name).items():
		if not n["levy_base"]:
			_post_room_levy(folios, reservation, night, n["base"])
	save_folios(folios)
	return len(posted_levy_lines(reservation.name)) - before


# A posted night is never re-priced in place: a later rate change reaches it
# only through these lines (kamra.settings "charged_night_rate_change"),
# dated the business date, with the night they belong to in stay_date.
RATE_ADJUSTMENT = "Rate Adjustment"


def charged_nights(reservation_name: str, digits: int = 2) -> dict:
	"""What the folios hold for each night of the stay already charged: the
	room line(s) posted for the night plus every rate adjustment made to it
	since, and the night's levy. {night: {base, tax, gst_rate, levy_base,
	levy_tax, folio}} - folio is where the night's room line went."""
	rows = frappe.db.sql(
		"""
		SELECT IF(fc.charge_type = %(adj)s, fc.stay_date, fc.posting_date) AS night,
		       fc.charge_type, fc.amount, fc.gst_rate, fc.parent
		FROM `tabFolio Charge` fc
		JOIN `tabFolio` f ON fc.parent = f.name
		WHERE (fc.reservation = %(res)s
		       OR (IFNULL(fc.reservation, '') = '' AND f.reservation = %(res)s))
		  AND """ + NOT_VOIDED + """
		  AND (fc.charge_type IN ('Room', 'Room Levy')
		       OR (fc.charge_type = %(adj)s AND fc.stay_date IS NOT NULL))
		ORDER BY fc.charge_type = 'Room' DESC, fc.amount DESC
		""", {"res": reservation_name, "adj": RATE_ADJUSTMENT}, as_dict=True)
	out: dict = {}
	for r in rows:
		key = str(r.night)
		amount = float(r.amount or 0)
		tax = amount * float(r.gst_rate or 0) / 100
		if r.charge_type == "Room Levy":
			if key in out:
				out[key]["levy_base"] += amount
				out[key]["levy_tax"] += tax
			continue  # a levy with no room line is not a charged night
		n = out.setdefault(key, {"base": 0.0, "tax": 0.0, "levy_base": 0.0,
		                         "levy_tax": 0.0, "folio": r.parent})
		n["base"] += amount
		n["tax"] += tax
	for n in out.values():
		n["base"] = round(n["base"], digits)
		n["gst_rate"] = round(n["tax"] / n["base"] * 100, 2) if n["base"] else 0.0
	return out


def post_rate_lines(reservation, lines: list) -> None:
	"""Post rate-change / rate-correction lines (from
	Reservation.hold_charged_nights, or of another `charge_type` that goes with
	a night) on the folio each night went to, dated the business date. Posted lines are never edited or deleted; a night
	whose folio has since been invoiced takes its line on the open folio."""
	from kamra.business_date import get_business_date
	day = get_business_date(reservation.property)
	folios: dict = {}
	for line in lines:
		name = line["folio"]
		if frappe.db.get_value("Folio", name, "status") == "Closed":
			name = target_folio(reservation, "Room")
		if name not in folios:
			folios[name] = bill_doc(name)
		folios[name].append("charges", {
			"posting_date": day,
			"stay_date": line["night"],
			"charge_type": line.get("charge_type") or RATE_ADJUSTMENT,
			"reservation": reservation.name,
			"description": line["description"],
			"qty": 1,
			"rate": line["amount"],
			"amount": line["amount"],
			"gst_rate": line["gst_rate"],
			"auto_posted": 1,
		})
	save_folios(folios)


def correct_night_tax(reservation) -> int:
	"""The tax of a stay's nights changed after some were billed (the guest's
	document arrived or was corrected later). Each billed night at another
	rate is reversed and posted again at the one the booking now holds, with
	the lines of a corrected rate (Reservation.hold_charged_nights), and so are
	its extra guests and its share of the voucher (sync_voucher): the bill ends
	at the booking's total. Returns how many nights it corrected."""
	from kamra.pricing import room_rate_digits
	digits = room_rate_digits(reservation.property)
	money = f",.{digits}f"
	billed = charged_nights(reservation.name, digits)
	lines = []
	for row in reservation.get("night_rates") or []:
		night = str(getdate(row.stay_date))
		held, rate = billed.get(night), float(row.gst_rate or 0)
		if not held or not held["base"] or abs(held["gst_rate"] - rate) < 0.01:
			continue
		base = held["base"]
		lines += [
			{"night": night, "folio": held["folio"], "amount": -base, "gst_rate": held["gst_rate"],
			 "description": f"Rate correction: night of {night} reversed at {base:{money}}"},
			{"night": night, "folio": held["folio"], "amount": base, "gst_rate": rate,
			 "description": f"Rate correction: night of {night} at {base:{money}}"},
		]
	nights = len(lines) // 2
	lines += _extra_guests_at_other_tax(reservation)
	if lines:
		post_rate_lines(reservation, lines)
	sync_voucher(reservation)
	return nights


def _extra_guests_at_other_tax(reservation) -> list[dict]:
	"""The lines that take the extra-guest charge of the billed nights from the
	tax it was posted with to the one those nights have now."""
	held: dict = {}
	for r in frappe.db.sql(
		"""
		SELECT IFNULL(fc.stay_date, fc.posting_date) AS night, fc.gst_rate, fc.amount, fc.parent
		FROM `tabFolio Charge` fc JOIN `tabFolio` f ON fc.parent = f.name
		WHERE (fc.reservation = %(res)s
		       OR (IFNULL(fc.reservation, '') = '' AND f.reservation = %(res)s))
		  AND fc.charge_type = 'Extra Guests' AND fc.auto_posted = 1 AND """ + NOT_VOIDED + """
		ORDER BY f.creation, fc.idx
		""", {"res": reservation.name}, as_dict=True):
		n = held.setdefault(str(r.night), {"folio": r.parent, "parts": {}})
		gst = round(float(r.gst_rate or 0), 2)
		n["parts"][gst] = n["parts"].get(gst, 0.0) + float(r.amount or 0)
	lines = []
	for night, n in sorted(held.items()):
		row = locked_night(reservation, night)
		gst = round(float(row.gst_rate or 0), 2) if row is not None else None
		wrong = {g: a for g, a in n["parts"].items() if g != gst and abs(a) >= 0.005}
		if gst is None or not wrong:
			continue
		text = f"Extra guests, night of {night}: tax corrected"
		# the same charge: where prices hold the tax, what changes is the net
		now = _extra_guests_net(reservation, gst)
		amount = sum(a * now / (_extra_guests_net(reservation, g) or now) if now else a
		             for g, a in wrong.items())
		lines += [{"night": night, "folio": n["folio"], "charge_type": "Extra Guests",
		           "amount": -a, "gst_rate": g, "description": text} for g, a in wrong.items()]
		lines.append({"night": night, "folio": n["folio"], "charge_type": "Extra Guests",
		              "amount": round(amount, 6), "gst_rate": gst, "description": text})
	return lines


def save_folios(folios: dict):
	"""Save each touched folio and post its new lines to the ledger."""
	from kamra.ledger import save_folio
	for doc in folios.values():
		_recalculate(doc)
		save_folio(doc)


def carried_forward_until(reservation_name: str):
	"""For a stay that was in house at go-live: the business date its
	opening balance was posted. Nights before it were billed by the old
	system and are inside that balance. None for every other stay."""
	cutoff = once_of("carried", reservation_name, _carried_of)
	return getdate(cutoff) if cutoff else None


def _carried_of(names) -> dict:
	"""{stay: the day of its opening balance, if it has one} (carried_forward_until), read at once."""
	return {**dict.fromkeys(names), **dict(frappe.db.sql(
		"SELECT " + _STAY + """, MAX(fc.posting_date) FROM `tabFolio Charge` fc JOIN `tabFolio` f ON fc.parent = f.name
		   """ + _BILLS_OF_STAYS + " WHERE fc.charge_type = 'Opening Balance' AND f.folio_type = 'Guest' AND " + _OF_STAYS
		+ " GROUP BY 1", {"names": tuple(names)}))}


def post_remaining_nights(reservation) -> int:
	"""At checkout: make sure every night of the stay is on its folio(s) -
	from go-live on, for a stay carried forward from the old system."""
	open_folio(reservation)  # guest folio always exists after checkout
	sync_voucher(reservation)
	folios: dict = {}
	posted = 0
	date = getdate(reservation.check_in_date)
	cutoff = carried_forward_until(reservation.name)
	if cutoff and cutoff > date:
		date = cutoff
	end = getdate(reservation.check_out_date)
	if getattr(reservation, "is_day_use", 0) and end == date:
		end = getdate(add_days(date, 1))  # day-use bills its one date
	while date < end:
		if post_room_night(reservation, date, folios):
			posted += 1
		date = getdate(add_days(date, 1))
	save_folios(folios)
	pay_nights_from_advances(reservation)
	return posted


def pay_nights_from_advances(reservation) -> None:
	"""What was paid for a stay before arrival follows its nights: when they are
	billed on the stay's Company folio or on its group's bill (kamra.group_money),
	the money leaves the guest's own folio for that one, so neither bill asks for
	it nor the check-out gives it back. To a Company folio only advances move: what
	a guest paid in house, or left as a security deposit, is their own."""
	if reservation.status != "Checked In" or not (reservation.get("group_booking") or reservation.get("company")):
		return
	from kamra.group_money import settle
	bills = once_of("company bills", reservation.name, _company_bills_of, of="folio")
	if reservation.get("group_booking"):
		# the group's bill is paid before the company's: what the guest needs back comes first from this one
		for folio in bills:
			_move_advance(reservation, folio, back=True)
		settle(reservation.group_booking)
	for folio in bills:
		_move_advance(reservation, folio)


def _company_bills_of(names) -> dict:
	"""{stay: its open Company folios}, read at once."""
	out: dict = {n: [] for n in names}
	for f in frappe.get_all("Folio", filters={"reservation": ("in", list(names)), "folio_type": "Company", "status": "Open"},
	                        fields=["name", "reservation"]):
		out[f.reservation].append(f.name)
	return out


# the reference of an advance moved to the bill that has the nights: whose it
# was, and on the guest's own folio where it went
ADVANCE_FROM = "Advance of"
ADVANCE_TO = "Advance to"


def _move_advance(reservation, to_folio: str, back: bool = False) -> float:
	"""The advances on a stay's guest folio pay first what is the guest's own there,
	the nights still to bill too (to_come_by_bill); what is left pays the folio that has
	the nights, up to what that one owes. The same money goes there whether the
	nights are billed one by one or all at once: what was moved and the guest needs
	after all (a later extra), or that folio does not owe any more, comes back. Two
	lines, one out and one in, by the means it was paid: no till sees them. `back`:
	only if it comes back. Returns the amount moved, below 0 when it came back."""
	name = frappe.db.get_value("Folio", {"reservation": reservation.name, "folio_type": "Guest", "status": "Open"})
	if not name or not frappe.db.exists("Folio Payment", {
			"parenttype": "Folio", "parent": name, "payment_kind": "Advance"}):
		return 0.0
	for folio in sorted((name, to_folio)):
		frappe.db.get_value("Folio", folio, "name", for_update=True)
	src, dst = frappe.get_doc("Folio", name), frappe.get_doc("Folio", to_folio)
	held = float(frappe.db.get_value("Security Deposit", {"reservation": reservation.name}, "balance") or 0)
	there = f"{ADVANCE_TO} {dst.name}"
	has: dict[str, float] = {}  # what is there of them now, by its means
	for p in src.payments:
		if p.reference == there:
			has[p.mode] = round(has.get(p.mode, 0.0) - float(p.amount or 0), 2)
	moved = round(sum(has.values()), 2)
	advances = [p for p in src.payments if p.payment_kind == "Advance" and float(p.amount or 0) > 0]
	given = -sum(float(p.amount or 0) for p in src.payments if p.reference != there and (
		float(p.amount or 0) < 0 or (p.reference or "").startswith(ADVANCE_TO)))
	free = -float(src.balance or 0) + moved - held
	# a refund may be of the advances: then they are not there to go, but none comes back for it
	pays = min(float(dst.balance or 0) + moved, max(moved, sum(float(p.amount) for p in advances) - given))
	if min(free, pays) > 0.005:
		waits = to_come_by_bill(reservation)
		free -= max(0.0, waits["Guest"] + waits["Group"])
	pays = round(max(0.0, min(free, pays)), 2)
	if abs(pays - moved) < 0.01 or (back and pays > moved):
		return 0.0
	left, by_mode = pays, {mode: -amount for mode, amount in has.items()}
	for p in reversed(advances):  # the first ones are those already given back
		part = round(min(left, float(p.amount)), 2)
		if part > 0:
			by_mode[p.mode] = round(by_mode.get(p.mode, 0.0) + part, 2)
			left = round(left - part, 2)
	rows = move_payments(src, dst, {m: a for m, a in by_mode.items() if a}, f"{ADVANCE_FROM} {reservation.name}")
	from kamra.ledger import record_payment_ledger, transfer_advances_to_guest
	transfer_advances_to_guest(reservation.name)
	for doc, row in rows:
		record_payment_ledger(doc, row.as_dict(), ledger="Guest")
	return round(pays - moved, 2)


def move_payments(src, dst, by_mode: dict, origin: str) -> list:
	"""Money already paid goes from one folio to another: for each mode, a line
	out and a line in (`origin` says there whose it was). Saves both; the caller
	puts the rows, [(folio, row)], on the ledger."""
	rows = []
	for mode, amount in by_mode.items():
		for doc, sign, reference in ((src, -1, f"{ADVANCE_TO} {dst.name}"), (dst, 1, origin)):
			doc.append("payments", {
				"posting_date": _business_date(doc.property), "payment_kind": "Payment", "mode": mode,
				"amount": sign * amount, "reference": reference,
				"currency": frappe.get_cached_value("Property", doc.property, "currency"),
			})
			rows.append((doc, doc.payments[-1]))
	for doc in (src, dst):
		_recalculate(doc)
		doc.save(ignore_permissions=True)
	return rows


def split_folio(reservation: str, folio_type: str = "Extra") -> str:
	"""Open an additional folio for a stay (Extra or Company) so charges
	can be routed/split - e.g. 70/30 corporate vs personal.

	If an empty folio of this type already exists, reuse it rather than
	piling up blank duplicates - you only ever need one unused split open."""
	res = frappe.get_doc("Reservation", reservation)
	for f in frappe.get_all(
		"Folio",
		filters={"reservation": reservation, "folio_type": folio_type,
		         "status": "Open"},
		fields=["name", "grand_total", "payments_total"],
	):
		if not f.grand_total and not f.payments_total:
			return f.name
	folio = frappe.get_doc({
		"doctype": "Folio",
		"property": res.property,
		"reservation": res.name,
		"guest": res.guest,
		"folio_type": folio_type,
		"status": "Open",
		"opened_on": now_datetime(),
	})
	_recalculate(folio)
	folio.insert(ignore_permissions=True)
	return folio.name


def transfer_charge(from_folio: str, charge_row: str, to_folio: str):
	"""Move one charge line between two open folios of the same stay."""
	transfer_charges(from_folio, [charge_row], to_folio)


def _folio_group(folio) -> str | None:
	return folio.get("group_booking") or frappe.db.get_value(
		"Reservation", folio.reservation, "group_booking")


def _assert_same_stay(src, dst):
	"""Charges may move within a stay, or within a group - company pays
	some rooms' charges on the master, guests settle the rest."""
	if src.reservation == dst.reservation:
		return
	sg, dg = _folio_group(src), _folio_group(dst)
	if sg and sg == dg:
		return
	frappe.throw(frappe._("Folios belong to different stays."))


def transfer_charges(from_folio: str, charge_rows: list, to_folio: str):
	"""Move several charge lines at once - one save per folio, so a
	corporate re-bill of a whole stay is a single operation."""
	src = frappe.get_doc("Folio", from_folio)
	dst = frappe.get_doc("Folio", to_folio)
	_assert_same_stay(src, dst)
	move_charges(src, dst, charge_rows)


def back_from_company(reservation) -> int:
	"""A platform now collects a stay in house whose company was being billed: what the
	platform was paid for leaves the company's open bill for the guest's, where the
	platform's payment goes. An issued bill is not touched. Returns the lines moved."""
	name = frappe.db.get_value("Folio", {
		"reservation": reservation.name, "folio_type": "Company", "status": "Open"})
	if not name:
		return 0
	src = frappe.get_doc("Folio", name)
	voided = voided_rows(src)
	rows = [c.name for c in src.charges if c.charge_type in _PLATFORM_PAID
	        and not c.get("reversal_of") and not voided.get(c.name)]
	if rows:
		transfer_charges(name, rows, open_folio(reservation))
		pay_nights_from_advances(reservation)  # an advance that had followed them comes back
	return len(rows)


@bell_if_over("src")
def move_charges(src, dst, charge_rows: list, reservation: str | None = None,
                 key: str | None = None):
	"""Take charge lines off one open folio and put them on another, ledger
	and all. Callers decide whose bill a line may move to: transfer_charges
	keeps it within a stay or group, pos.move_room_bill to the right room.
	`reservation` re-points the lines at another stay."""
	if "Closed" in (src.status, dst.status):
		frappe.throw(frappe._("Both folios must be open to transfer charges."))
	from kamra.ledger import ledger_charges, reverse_ledger_for_charge
	moved = []
	voided = voided_rows(src)
	for charge_row in charge_rows:
		row = next((c for c in src.charges if c.name == charge_row), None)
		if not row:
			frappe.throw(frappe._("Charge {0} not found on {1}.").format(charge_row, src.name))
		if row.get("reversal_of") or voided.get(row.name):
			frappe.throw(frappe._("A voided line and its reversal stay on the folio they were posted to."))
		if row.get("is_alcohol") and dst.folio_type in ("Company", "Group"):
			frappe.throw(frappe._("Alcohol cannot be billed to a company folio."))
		dst.append("charges", {
			"posting_date": row.posting_date,
			"stay_date": row.get("stay_date"),
			"charge_type": row.charge_type,
			"reservation": reservation or row.get("reservation"),
			"description": row.description,
			"qty": row.qty,
			"rate": row.rate,
			"amount": row.amount,
			"gst_rate": row.gst_rate,
			"auto_posted": row.auto_posted,
			"is_alcohol": row.get("is_alcohol"),
			# the line keeps the codes it was posted with
			"transaction_code": row.get("transaction_code"),
			"gl_code": row.get("gl_code"),
			"idempotency_key": party_mark(row.get("idempotency_key")) or key,
		})
		moved.append(dst.charges[-1])
		src.charges.remove(row)
		# the line leaves this folio's ledger and joins the target's
		reverse_ledger_for_charge(src.property, src.name, row.name,
		                          f"to {dst.name}", prefix="TRANSFER")
	_recalculate(src)
	_recalculate(dst)
	src.save(ignore_permissions=True)
	dst.save(ignore_permissions=True)
	ledger_charges(dst, moved)
	return moved


@bell_if_over("from_folio")
def split_charge(from_folio: str, charge_row: str, to_folio: str,
                 percent: float | None = None,
                 amount: float | None = None, credit: bool = False) -> dict:
	"""Split one charge line between two open folios of the same stay -
	the 70/30 corporate deal, the shared room, the disputed minibar.
	Give either a percent (of the line) or an absolute amount to move.
	Conservation is exact: source keeps base − part, target gets part.
	credit=True splits an allowance line instead (both parts stay
	negative); only the server does that, following the charges it wrote
	down."""
	src = frappe.get_doc("Folio", from_folio)
	dst = frappe.get_doc("Folio", to_folio)
	if from_folio == to_folio:
		frappe.throw(frappe._("Pick a different folio to split into."))
	_assert_same_stay(src, dst)
	if "Closed" in (src.status, dst.status):
		frappe.throw(frappe._("Both folios must be open to split charges."))
	row = next((c for c in src.charges if c.name == charge_row), None)
	if not row:
		frappe.throw(frappe._("Charge {0} not found on {1}.").format(charge_row, from_folio))
	if row.get("reversal_of") or voided_rows(src).get(row.name):
		frappe.throw(frappe._("A voided line and its reversal can't be split."))
	base = Decimal(str(row.amount or 0))
	sign = -1 if credit else 1
	base *= sign  # work on the line's size; the sign goes back on below
	if base <= 0 or (credit and row.charge_type != "Allowance"):
		frappe.throw(frappe._("Only positive charge lines can be split."))
	if percent:
		part = (base * Decimal(str(percent)) / 100).quantize(Decimal("0.01"))
	elif amount:
		part = abs(Decimal(str(amount))).quantize(Decimal("0.01"))
	else:
		frappe.throw(frappe._("Give a percent or an amount to split off."))
	if part <= 0 or part >= base:
		from kamra.localization import money_text
		frappe.throw(frappe._("Split must be between 0 and {0} (exclusive).").format(money_text(src.property, base)))
	if row.get("is_alcohol") and dst.folio_type in ("Company", "Group"):
		frappe.throw(frappe._("Alcohol cannot be billed to a company folio."))

	remainder = (base - part) * sign
	part *= sign
	row.amount = float(remainder)
	row.rate = float(remainder)
	row.qty = 1
	dst.append("charges", {
		"posting_date": row.posting_date,
		"stay_date": row.get("stay_date"),
		"charge_type": row.charge_type,
		"reservation": row.get("reservation"),
		"description": f"{row.description} · split",
		"allowance_serial": row.get("allowance_serial"),
		"qty": 1,
		"rate": float(part),
		"amount": float(part),
		"gst_rate": row.gst_rate,
		"auto_posted": row.auto_posted,
		"is_alcohol": row.get("is_alcohol"),
		"transaction_code": row.get("transaction_code"),
		"gl_code": row.get("gl_code"),
		"idempotency_key": party_mark(row.get("idempotency_key")),
	})
	part_row = dst.charges[-1]
	_recalculate(src)
	_recalculate(dst)
	src.save(ignore_permissions=True)
	dst.save(ignore_permissions=True)
	# the split-off part (with its tax) leaves the source line's ledger and
	# is posted on the target's
	from kamra.ledger import ledger_charges, reverse_ledger_for_charge
	reverse_ledger_for_charge(src.property, src.name, row.name,
	                          f"to {dst.name}", amount=float(part_row.total or 0),
	                          prefix="SPLIT")
	ledger_charges(dst, [part_row])
	return {"kept": float(remainder), "moved": float(part)}


def open_guest_bills(reservation: str, names: list | None = None) -> list[dict]:
	"""A separate bill for each guest sharing the room. The main guest keeps
	the stay's Guest folio; everyone else gets an Extra folio made out to
	them (bill_to_name), so each bill is invoiced in that guest's name.
	`names` defaults to the stay's other occupants. Asking twice for the
	same name returns the bill that is already open."""
	res = frappe.get_doc("Reservation", reservation)
	if res.status != "Checked In":
		frappe.throw(frappe._("Separate bills open once the guests are checked in."))
	main = (res.guest_name or "").strip().lower()
	if names is None:
		names = [o.full_name for o in res.get("occupants") or []]
	wanted = []
	for n in names:
		n = (n or "").strip()
		if n and n.lower() != main and n.lower() not in {w.lower() for w in wanted}:
			wanted.append(n)
	if not wanted:
		frappe.throw(frappe._("Add the other guests' names to the stay first."))
	out = []
	for n in wanted:
		existing = frappe.db.get_value(
			"Folio", {"reservation": res.name, "folio_type": "Extra",
			          "status": "Open", "bill_to_name": n})
		if not existing:
			folio = frappe.get_doc({
				"doctype": "Folio", "property": res.property,
				"reservation": res.name, "guest": res.guest,
				"folio_type": "Extra", "bill_to_name": n[:140],
				"status": "Open", "opened_on": now_datetime(),
			})
			_recalculate(folio)
			folio.insert(ignore_permissions=True)
			existing = folio.name
		out.append({"folio": existing, "name": n})
	return out


def share_charges(from_folio: str, charge_rows: list, to_folios: list,
                  shares: list | None = None) -> dict:
	"""Share charge lines (the room nights, usually) between the guests'
	bills: each line is cut into one part per target bill, evenly by
	default or by `shares` (a percent per target), and the source bill
	keeps the rest, rounding included. Every cut goes through split_charge,
	so each part keeps its line's tax rate and its own ledger legs."""
	to_folios = [f for f in to_folios if f and f != from_folio]
	if not to_folios or len(set(to_folios)) != len(to_folios):
		frappe.throw(frappe._("Pick the other guests' bills to share with."))
	# a line listed twice would be cut twice: more than its share leaves
	charge_rows = list(dict.fromkeys(charge_rows or []))
	if not charge_rows:
		frappe.throw(frappe._("Pick the charges to share."))
	if shares:
		shares = [Decimal(str(x)) for x in shares]
		if len(shares) != len(to_folios) or any(x <= 0 for x in shares) \
				or sum(shares) >= 100:
			frappe.throw(frappe._("Give each other bill a share above 0%; "
			                      "together under 100%."))
	else:
		shares = [Decimal(100) / (len(to_folios) + 1)] * len(to_folios)
	src = frappe.get_doc("Folio", from_folio)
	bases = {c.name: Decimal(str(c.amount or 0)) for c in src.charges}
	moved = Decimal(0)
	for row in charge_rows:
		if row not in bases:
			frappe.throw(frappe._("Charge {0} is not on {1}.").format(row, from_folio))
		if bases[row] <= 0:
			frappe.throw(frappe._("Only charges above zero can be shared."))
		left = bases[row]
		for target, pct in zip(to_folios, shares):
			part = (bases[row] * pct / 100).quantize(Decimal("0.01"))
			# a line too small to cut for everyone (0.02 three ways): skip
			# the parts that would round to nothing or take all of it
			if 0 < part < left:
				split_charge(from_folio, row, target, amount=float(part))
				moved += part
				left -= part
	return {"lines": len(charge_rows), "moved": float(moved)}


def _stay_base(reservation) -> float:
	"""The stay's money before tax, what a fee on the whole stay is a share of.
	A booking priced as a whole (an OTA's total, an amount the desk typed) has
	no breakdown: its total less the tax it holds. 6 decimals, what a night
	keeps at most, take the float noise off."""
	from kamra.indicator_math import base_of
	return round(base_of(reservation.amount_before_tax, reservation.amount_after_tax,
	                     reservation.tax_amount), 6)


def _stay_parts(reservation) -> dict[float, float]:
	"""{tax %: what the stay sells at that rate, before tax}, its voucher taken
	off: what splits a fee on the whole stay between its tax rates."""
	parts: dict[float, float] = {}

	def add(amount, gst):
		if amount > 0:
			gst = round(float(gst or 0), 2)
			parts[gst] = parts.get(gst, 0.0) + float(amount)

	rows = reservation.stay_night_rows() if reservation.get("night_rates") else []
	left = 1 - _voucher_share(reservation) if rows else 1.0
	# a platform's total with no breakdown is its nights alone
	itemised = bool(float(reservation.amount_before_tax or 0))
	for row in rows:
		for amount, gst in reservation._night_parts(row, on_top=itemised):
			add(amount * left, gst)
	if rows and itemised:
		gst = rows[0].gst_rate
		levy, levy_tax = reservation._fixed_levy_money(len(rows), gst)
		add(levy, gst if levy_tax else 0)
		for amount, pct in stay_fees(reservation):
			add(amount, pct)
	if not parts:  # booked before rates were locked
		parts[_room_gst(reservation) if reservation.get("room_type") else 0.0] = 1.0
	return parts


def fee_total(reservation, basis: str, pct: float | None = None) -> float:
	"""What the guest pays for a cancellation/no-show fee, tax included:
	'Full Stay' is the booking's total, `pct` (a band of a tiered policy) that
	share of it, 'First Night' that night with its tax and its share of the
	voucher. Never more than the total. Half a cent goes up."""
	from kamra.ledger import home_currency, round_to
	from kamra.pricing import advance_digits
	total = float(reservation.amount_after_tax or 0) \
		or _stay_base(reservation) + float(reservation.tax_amount or 0)
	if pct is not None:
		amount = total * float(pct) / 100
	elif basis == "Full Stay":
		amount = total
	elif basis == "First Night":
		amount = (_nightly_room_rate(reservation, reservation.check_in_date)
		          * (1 - _voucher_share(reservation)) * (1 + _room_gst(reservation) / 100))
	else:
		return 0.0
	# 6 decimals, what a night keeps at most, take the float noise off
	return round_to(round(max(0.0, min(amount, total)), 6),
	                advance_digits(home_currency(reservation.property)))


def fee_lines(reservation, basis: str, pct: float | None = None) -> list[tuple[float, float]]:
	"""fee_total as folio lines, [(amount before tax, tax %)]: one per tax rate
	of the stay, each with its share, so the fee carries the tax of every night
	and not the first one's. 6 decimals: in cents the lines plus their tax could
	miss the total by one."""
	total = fee_total(reservation, basis, pct)
	if total <= 0:
		return []
	parts = {_room_gst(reservation): 1.0} if pct is None and basis == "First Night" \
		else _stay_parts(reservation)
	gross = sum(amount * (1 + gst / 100) for gst, amount in parts.items())
	return [(round(amount * total / gross, 6), gst)
	        for gst, amount in sorted(parts.items(), reverse=True)]


def policy_fee(reservation, basis: str, pct: float | None = None) -> float:
	"""A cancellation/no-show fee before tax (the tax rides on its folio
	lines). fee_total is what the guest pays."""
	return round(sum(amount for amount, _gst in fee_lines(reservation, basis, pct)), 6)


def post_policy_fee(reservation, basis: str, label: str,
                    pct: float | None = None,
                    posting_date: str | None = None) -> float:
	"""Open the guest folio and post a policy fee (no-show / late
	cancellation), one line per tax rate (fee_lines). Returns the pre-tax
	amount posted.

	`pct` posts that percentage of the stay, for a tiered policy.
	`posting_date` is the business day the fee belongs to: the night audit
	passes the date it is closing; left out (a cancellation at the desk) it
	is the property's current business date - never the calendar, which
	runs a day ahead between midnight and the audit."""
	lines = fee_lines(reservation, basis, pct)
	if not lines:
		return 0.0
	folio = frappe.get_doc("Folio", open_folio(reservation, ended=True))
	if folio.status == "Closed":
		return 0.0
	already = any(c.description == label for c in folio.charges)
	if already:
		return 0.0
	if not posting_date:
		from kamra.business_date import get_business_date
		posting_date = get_business_date(reservation.property)
	for amount, gst in lines:
		folio.append("charges", {
			"posting_date": str(posting_date),
			"charge_type": "Misc",
			"reservation": reservation.name,
			"description": label,
			"qty": 1,
			"rate": amount,
			"amount": amount,
			"gst_rate": gst,
			"auto_posted": 1,
		})
	_recalculate(folio)
	from kamra.ledger import save_folio, transfer_advances_to_guest
	save_folio(folio)
	# the advance now pays the fee: it leaves the Deposit ledger (money held
	# for an arrival) for the Guest ledger, as at check-in. Left behind, a
	# no-show's advance showed as still held while its folio read settled.
	transfer_advances_to_guest(reservation.name, business_date=str(posting_date))
	return round(sum(amount for amount, _gst in lines), 6)


def close_folio(folio_name: str) -> str:
	"""Close the folio and assign the GST invoice number.

	A folio closes only when it is settled: what the guest owes is paid, what
	the company owes has moved to the city ledger (transfer_to_city_ledger
	zeroes it with a Company Credit payment), and nothing is owed back.
	Closing with money on it was how a guest left owing."""
	folio = frappe.get_doc("Folio", folio_name)
	if folio.status == "Closed":
		return folio.invoice_number
	_recalculate(folio)
	balance = float(folio.balance or 0)
	if abs(balance) > 0.01:
		from kamra.localization import money_text
		if balance > 0:
			frappe.throw(frappe._(
				"Cannot close the folio: {0} is still owed. Collect "
				"payment, or move the company's share to the city ledger, "
				"first.").format(money_text(folio.property, balance)))
		frappe.throw(frappe._(
			"Cannot close the folio: {0} is owed back to the guest. "
			"Issue the refund first.").format(money_text(folio.property, -balance)))
	from frappe.model.naming import make_autoname

	folio.status = "Closed"
	folio.closed_on = now_datetime()
	# one series per property: each GSTIN must have its own unique
	# invoice series, and GST caps invoice numbers at 16 chars - a short
	# initials code keeps INV-KDP-26-00001 inside the limit
	code = "".join(w[0] for w in folio.property.split())[:3].upper()
	folio.invoice_number = make_autoname(f"INV-{code}-.YY.-.#####")
	_recalculate(folio)
	folio.save(ignore_permissions=True)
	# a company bill moved to the city ledger at checkout, before it had a
	# number: the account's bill takes the invoice number now
	frappe.db.set_value("City Ledger Entry", {
		"folio": folio.name, "kind": "Invoice", "invoice_number": ("is", "not set")},
		"invoice_number", folio.invoice_number)
	# statutory e-invoicing (ZATCA in Saudi Arabia) - the pack decides
	from kamra import localization as loc
	loc.on_invoice_issued(loc.pack_for(folio.property), folio.name)
	return folio.invoice_number


def _business_date(property: str) -> str:
	from kamra.business_date import get_business_date
	return str(get_business_date(property))


@bell_if_over("folio_name")
def post_allowance(folio_name: str, amount: float, reason: str,
                   gst_rate: float = 0, approver: str | None = None,
                   requested_by: str | None = None,
                   serial: str | None = None) -> str:
	"""A negative adjustment against a specific folio - the hotel writes off
	part of a charge (service recovery, dispute) WITHOUT touching the original
	line, so the trail stays honest. GST reverses at the same rate as the
	charge being adjusted."""
	folio = frappe.get_doc("Folio", folio_name)
	if folio.status == "Closed":
		frappe.throw(frappe._("This folio is settled - pass the allowance on the "
		             "guest's open folio, or cancel the invoice first."))
	amount = abs(float(amount))
	if not amount:
		frappe.throw(frappe._("Allowance amount is required."))
	if not (reason or "").strip():
		frappe.throw(frappe._("An allowance needs a reason - it goes on the record."))
	folio.append("charges", {
		# the business date, like every other folio line: the calendar runs a
		# day ahead between midnight and the audit
		"posting_date": _business_date(folio.property),
		"charge_type": "Allowance",
		"description": reason.strip(),
		"allowance_serial": serial,
		"qty": 1,
		"rate": -amount,
		"amount": -amount,
		"gst_rate": float(gst_rate or 0),
	})
	_recalculate(folio)
	from kamra.ledger import save_folio
	save_folio(folio)
	from kamra.localization import money_text
	from kamra.savings import log_action
	log_action("post_allowance", "Folio", folio.name, folio.property,
	           rationale=f"Allowance {money_text(folio.property, amount)} - {reason.strip()}"
	                     + (f" (asked by {requested_by})"
	                        if requested_by and requested_by != frappe.session.user
	                        else ""),
	           approver=approver,
	           after_snapshot={"serial": serial} if serial else None)
	if folio.reservation and frappe.db.get_value("Reservation", folio.reservation, "status") == "Checked In":
		from kamra.channel_payments import follow_card
		follow_card(folio.reservation)  # what had gone back to the platform's card was for this
	from kamra.channel_payments import platform_fee_follows
	platform_fee_follows(folio.reservation)
	return folio.name


@bell_if_over("folio_name")
def void_charge(folio_name: str, charge_row: str, reason: str = "") -> dict:
	"""Void a wrong charge line on an OPEN folio - the correction path for
	a mis-posted bill (wrong amount, duplicate, wrong guest). The line stays
	on the folio and a line of the opposite sign follows it (same charge
	type and transaction code, the reason and who voided it), posted to the
	ledger like any other line, so the pair nets to zero and the bill keeps
	its trail (OPERA's adjustment). Once the folio is invoiced, use an
	allowance instead. Every void is logged with who and why."""
	folio = frappe.get_doc("Folio", folio_name)
	if folio.status == "Closed":
		frappe.throw(frappe._("This folio is settled - post an allowance to reverse a "
		             "charge, or cancel the invoice first."))
	if not (reason or "").strip():
		frappe.throw(frappe._("A void needs a reason - it goes on the record."))
	row = next((c for c in folio.charges if c.name == charge_row), None)
	if not row:
		frappe.throw(frappe._("That charge line is not on this folio."))
	if row.get("reversal_of"):
		frappe.throw(frappe._("This line reverses a void and can't be voided. Post the "
		             "charge again if it was right."))
	if voided_rows(folio).get(row.name):
		frappe.throw(frappe._("This line is already voided."))
	removed = {"charge_type": row.charge_type, "description": row.description,
	           "amount": row.amount}
	line = {**removed, "row": row.name, "posting_date": row.posting_date,
	        "gst_rate": row.gst_rate, "reservation": row.get("reservation")}
	from kamra.business_date import get_business_date
	from kamra.ledger import _original_charge_entry, code_for_charge_type, record_charge_ledger
	folio.append("charges", {
		"posting_date": get_business_date(folio.property),
		"stay_date": row.get("stay_date"),
		"charge_type": row.charge_type,
		"transaction_code": row.get("transaction_code")
		or code_for_charge_type(row.charge_type),
		"reservation": row.get("reservation"),
		"description": f"VOID: {row.description or row.charge_type} - {reason.strip()}"[:140],
		"allowance_serial": row.get("allowance_serial"),
		"qty": row.qty,
		"rate": -float(row.rate or 0),
		"amount": -float(row.amount or 0),
		"gst_rate": row.gst_rate,
		"auto_posted": row.auto_posted,
		"is_alcohol": row.get("is_alcohol"),
		"reversal_of": row.name,
		"void_reason": reason.strip(),
		"voided_by": frappe.session.user,
	})
	_recalculate(folio)
	folio.save(ignore_permissions=True)
	# the reversal line's own ledger entry, linked to the original's; a line
	# that never reached the ledger (posted before it existed) takes none,
	# so the folio and its ledger stay equal
	first = _original_charge_entry(folio.name, row.name)
	if first:
		record_charge_ledger(folio, folio.charges[-1].as_dict(), reversal_of=first.name)
	from kamra.webhooks import emit_charge_voided
	emit_charge_voided(folio, line, reason or "")
	from kamra.localization import money_text
	from kamra.savings import log_action
	log_action("void_charge", "Folio", folio.name, folio.property,
	           rationale=f"Voided {removed['charge_type']} "
	                     f"{removed['description']} "
	                     f"{money_text(folio.property, removed['amount'])}"
	                     + (f" - {reason}" if reason else ""))
	return {"folio": folio.name, "removed": removed, "reversal": folio.charges[-1].name,
	        "balance": folio.balance}


def voided_rows(folio) -> dict:
	"""{voided line: its reversal line} on a loaded folio."""
	return {c.reversal_of: c.name for c in folio.charges if c.get("reversal_of")}


def part_settle(folio_name: str) -> dict:
	"""Interim invoice mid-stay: freeze the fully-paid folio with a real
	invoice number and open a fresh one so the stay keeps running - the
	long-stay pattern (guests settling every N days without checking out).
	The room stays occupied; only the bill closes."""
	folio = frappe.get_doc("Folio", folio_name)
	if folio.status == "Closed":
		frappe.throw(frappe._("This folio is already settled."))
	_recalculate(folio)
	if round(folio.balance or 0, 2) != 0:
		frappe.throw(frappe._("Settle the balance first - an interim invoice needs "
		             "the folio fully paid."))
	if not folio.charges:
		frappe.throw(frappe._("Nothing to invoice on this folio."))
	invoice = close_folio(folio.name)
	fresh = frappe.get_doc({
		"doctype": "Folio",
		"property": folio.property,
		"reservation": folio.reservation,
		"guest": folio.guest,
		"folio_type": folio.folio_type,
		"status": "Open",
		"opened_on": now_datetime(),
		"group_booking": folio.get("group_booking"),
	})
	_recalculate(fresh)
	fresh.insert(ignore_permissions=True)
	return {"invoice_number": invoice, "closed_folio": folio.name,
	        "new_folio": fresh.name}


def cancel_invoice(folio_name: str, reason: str) -> dict:
	"""Void a generated invoice the auditable way: the number goes to the
	Cancelled Invoice register (finance never loses a bill in the sequence,
	and the old bill stays printable), then the folio reopens so it can be
	corrected and re-closed under a fresh number."""
	folio = frappe.get_doc("Folio", folio_name)
	if folio.status != "Closed" or not folio.invoice_number:
		frappe.throw(frappe._("Only a settled folio with an invoice can be cancelled."))
	if folio.folio_type == "Account":
		# reopened, an account invoice has no stay to correct it from and
		# nothing would reissue it: the AR way out is a credit note
		frappe.throw(frappe._("An account invoice can't be cancelled - issue a credit "
		             "note against it instead."))
	if not (reason or "").strip():
		frappe.throw(frappe._("A cancellation needs a reason - it goes on the record."))
	frappe.get_doc({
		"doctype": "Cancelled Invoice",
		"property": folio.property,
		"folio": folio.name,
		"invoice_number": folio.invoice_number,
		"grand_total": folio.grand_total,
		"cancelled_on": now_datetime(),
		"reason": reason.strip(),
	}).insert(ignore_permissions=True)
	old = folio.invoice_number
	# the company's account stops quoting the cancelled number; the bill
	# takes its new one when the folio closes again
	frappe.db.set_value("City Ledger Entry", {
		"folio": folio.name, "kind": "Invoice", "invoice_number": old},
		"invoice_number", None)
	folio.invoice_number = None
	folio.status = "Open"
	folio.closed_on = None
	frappe.flags.kamra_invoice_cancel = True
	try:
		folio.save(ignore_permissions=True)
	finally:
		frappe.flags.kamra_invoice_cancel = False
	# where the authority forbids cancelling (ZATCA), this issues the
	# credit note that reverses the invoice
	from kamra import localization as loc
	loc.on_invoice_cancelled(loc.pack_for(folio.property), folio.name, old,
	                         reason.strip())
	return {"cancelled": old, "folio": folio.name}


def apply_no_show(res, pol, decision, business_date) -> dict:
	"""Mark one stay No Show and apply the property's no-show fee policy
	(`decision` from kamra.no_show.audit_outcome): the fee is posted on
	the business date being closed, or waived for an OTA booking. Used by
	the night audit and by the End of Day "Mark no-show" action, so both
	charge the same way. Returns the audit pack's no-show row."""
	before = res.status
	frappe.db.set_value("Reservation", res.name, "status", "No Show")
	void_stay_lines(res.name, "No-show")
	# a direct status write skips the Reservation doc events, so tell the
	# webhook subscribers here
	from kamra.webhooks import emit, reservation_payload
	emit("reservation.modified", res.property,
	     {**reservation_payload(res), "status": "No Show",
	      "changes": {"status": [before, "No Show"]}})
	# and the bell, the live desk screens and the channel push, for the same
	# reason: the room is free again, so OTAs should see it now, not at the
	# hourly push_all_ari
	from kamra.notifications import no_show
	no_show(res)
	from kamra.channel_manager import enqueue_property_push
	from kamra.realtime import notify
	notify(res, "on_update")
	enqueue_property_push(res.property)
	ns = {"reservation": res.name, "guest_name": res.guest_name,
	      "room_type": (res.room_type or "").split("-")[-1],
	      "check_in_date": str(res.check_in_date),
	      "source": res.get("channel") or res.get("source"),
	      "fee": decision.fee, "fee_amount": 0.0,
	      "outcome": "No show - no fee"}
	if decision.fee == "waived":
		ns["outcome"] = f"No show - fee waived ({decision.reason})"
	elif decision.fee == "charge":
		fee = post_policy_fee(res, pol.charge,
		                      fee_label(res.property, NO_SHOW_FEE, pol.charge),
		                      posting_date=business_date)
		ns["fee_amount"] = round(float(fee or 0), 2)
		ns["outcome"] = f"No show - {pol.charge.lower()} fee posted"
	from kamra.channel_payments import follow_card
	follow_card(res.name)  # a fee the platform's card had already paid
	from kamra.group_money import settle
	settle(res.get("group_booking"))
	# an app that settles the fee its own way (the status write above skips the
	# Reservation's doc events): before the group's bell and the audit pack's money
	for method in frappe.get_hooks("kamra_after_no_show") or []:
		frappe.get_attr(method)(res.name)
	from kamra.over_paid import bell_if_group_left
	left = bell_if_group_left(res, before)
	if left:
		ns["warning"] = left
	ns.update(no_show_money(res.name))
	return ns


NO_SHOW_FORFEIT = "Forfeited advance (no-show)"
CREDIT_ACTIONS = ("Refund", "Keep as forfeited deposit")


def no_show_credit(reservation: str) -> float:
	"""What a No Show's open guest folio holds for the guest after the fee:
	the advance paid beyond it. 0 when the folio is settled, owes, or does
	not exist."""
	row = frappe.db.get_value(
		"Folio", {"reservation": reservation, "folio_type": "Guest",
		          "status": ("!=", "Closed")}, "balance")
	return round(max(0.0, -float(row or 0)), 2)


def no_show_money(reservation: str) -> dict:
	"""What a No Show's open guest folio holds beyond the fee, by whose it is, as the
	booking's page says it: `card`, charged to the platform's virtual card beyond what
	it pays for, goes back to that card whole, whatever the guest owes; `credit`, the
	guest's own; `owes`, what the guest still owes then (channel_payments.over_on_card).
	What the desk charged to that card without its mark is the card's by the one rule of
	whose each payment is (channel_payments.card_over). `guest_after`, what goes back to
	the guest besides `credit` once the virtual card is charged its part of the fee, when
	the guest paid with money of their own (channel_payments.card_first): the bill gives
	back only what is over the fee now, and `credit` + `guest_after` is what the booking's
	page says goes back (collection's guest_refund), whatever is done with `credit`."""
	from kamra.api import _stay_balance
	from kamra.channel_payments import (VIRTUAL_CARD, _guest_payments, card_over, card_paid_over, collection,
	                                    over_on_card)
	res = frappe.get_doc("Reservation", reservation)
	pays = _guest_payments(res)
	credit, card = no_show_credit(res.name), card_over(res, pays)
	if card <= 0.01:
		after = 0.0
		if res.ota_collect == VIRTUAL_CARD:
			told = collection(res, _stay_balance(res.name)) or {}
			if told.get("state") == "to_collect":
				after = round(max(0.0, float(told.get("guest_refund") or 0) - credit), 2)
		return {"card": 0.0, "credit": credit, "owes": 0.0, "guest_after": after}
	owes = over_on_card(res, _stay_balance(res.name))[1] if card_paid_over(res, pays) > 0.01 else card - credit
	return {"card": card, "credit": round(max(0.0, credit - card), 2), "owes": round(max(0.0, owes), 2),
	        "guest_after": 0.0}


def settle_no_show_credit(res, action: str, reason: str, mode: str | None = None,
                          pin: str | None = None) -> dict:
	"""Refund a no-show's credit to the guest, or keep it as a forfeited
	deposit (a charge at the room's tax rate whose total is the credit, so
	the folio settles at zero). Either way the advance first leaves the
	Deposit ledger for the Guest ledger, as post_policy_fee does, so the
	refund or the forfeit charge clears the Guest ledger and nothing is left
	shown as held. What is over on the platform's virtual card (no_show_money)
	is not the guest's: it goes back to that card first, against its own payment,
	and `action` and `mode` are only for what is left."""
	if res.status != "No Show":
		frappe.throw(frappe._("Only a No Show's credit is settled here (this one is {0}).")
		             .format(frappe._(res.status, context="reservation status").lower()))
	if action not in CREDIT_ACTIONS:
		frappe.throw(frappe._("Choose Refund or Keep as forfeited deposit."))
	if not (reason or "").strip():
		frappe.throw(frappe._("A reason is required."))
	money = no_show_money(res.name)
	credit, card = money["credit"], money["card"]
	if credit <= 0 and card <= 0:
		frappe.throw(frappe._("This no-show has no credit on its folio."))
	if credit <= 0 and action != "Refund":
		frappe.throw(frappe._("What is over was charged to the platform's virtual card: it goes back to that card."))
	folio = frappe.db.get_value(
		"Folio", {"reservation": res.name, "folio_type": "Guest",
		          "status": ("!=", "Closed")}, "name")
	from kamra.business_date import get_business_date
	from kamra.ledger import transfer_advances_to_guest
	bd = str(get_business_date(res.property))
	transfer_advances_to_guest(res.name, business_date=bd)
	from kamra.api import _refund_folio_payment
	said, theirs = f"No-show credit refund: {reason.strip()}", []
	if card > 0:
		from kamra.channel_payments import _cards_payments, _guest_payments, paid_by_the_guest
		from kamra.checkout import _refund_sources, _set_against
		doc = frappe.get_doc("Folio", folio)
		theirs, cards = _refund_sources(res, doc, paid_by_the_guest(res, doc.payments),
		                                _cards_payments(res, _guest_payments(res)))
		for r in _set_against(card, cards, {"mode": "Card"}):
			_refund_folio_payment(folio, r["amount"], r["mode"], said, pin=pin, refund_of=r.get("payment_row"))
	if credit > 0 and action == "Refund":
		rows = _set_against(credit, theirs, {}) if theirs else [{"amount": credit}]
		for r in rows:  # by the means the desk says, against what the guest paid
			_refund_folio_payment(folio, r["amount"], mode or "Cash", said, pin=pin, refund_of=r.get("payment_row"))
	elif credit > 0:
		from kamra.api import _pin_guard, _post_folio_charge
		_pin_guard(folio, pin)
		gst = Decimal(str(_room_gst(res)))
		# pre-tax so that amount + tax is the credit; what rounding leaves
		# (under a cent) is inside close_folio's tolerance
		pre = (Decimal(str(credit)) * 100 / (100 + gst)).quantize(Decimal("0.01"))
		# the reason stays out of the description: words in it must not
		# re-tax the line (_resolve_charge_gst reads the description)
		_post_folio_charge(folio, "Misc", NO_SHOW_FORFEIT, float(pre),
		                   gst_rate=float(gst), posting_date=bd,
		                   reservation=res.name)
	from kamra.localization import money_text
	from kamra.savings import log_action
	log_action("no_show_credit", "Reservation", res.name, res.property,
	           rationale=f"{res.name} no-show credit {money_text(res.property, credit or card)}: "
	                     f"{action.lower()} - {reason.strip()[:100]}"
	                     + (f" ({money_text(res.property, card)} back to the virtual card)" if card else ""))
	left = no_show_money(res.name)
	return {"reservation": res.name, "action": action, "amount": round(credit + card, 2),
	        "credit": left["credit"], "card": left["card"], "owes": left["owes"]}


def audit_clock(property: str):
	"""When the audit is running, on the property's clock - what a late
	arrival's ETA is compared with. Its own function so tests can pin it."""
	from kamra.no_show import property_now
	return property_now(property)


def run_night_audit(property: str, business_date: str | None = None,
                    acknowledge=None, note: str | None = None,
                    mode: str | None = None) -> dict:
	"""Automated end-of-day: open missing folios, post the night's room
	charges for every in-house guest, flag no-shows. Closes only the
	property's current business date; a retry for a date that already
	closed returns ``already_ran`` instead of posting twice.

	The night audit checklist (kamra.night_audit) runs first:

	mode "manual" (Billing, REST, MCP): refused while a blocking check has
	  items, unless every one is listed in ``acknowledge`` with a ``note``
	  (the reason) - who acknowledged it and when is stored on the run.
	  Before the automatic audit's time, guests still to arrive block it and
	  only the hotel's administration may go on (night_audit.require_early_close).
	mode "scheduled" (the 15 minute tick): follows the property's
	  na_auto_audit_with_blockers - "Run and report exceptions" closes the
	  day and records the blockers as exceptions; "Hold and alert" leaves
	  the business date and alerts Hotel Admin and Finance.
	mode None (an internal call): never gated; open blockers are recorded
	  as exceptions.

	Every run saves its audit pack (night_audit.build_pack) on the record."""
	# In non-request contexts (the 3 AM scheduler, bench console) frappe.local.lang
	# is unset, which makes Frappe's number/currency formatting raise
	# UnboundLocalError. Default it so the audit runs everywhere.
	if not getattr(frappe.local, "lang", None):
		frappe.local.lang = "en"
	from kamra.business_date import ensure_business_date, get_business_date
	ensure_business_date(property)
	current = get_business_date(property)
	business_date = str(getdate(business_date or current))
	# look the run up per property AND date - a global per-date lookup would
	# make the second property's audit silently no-op every night. Checked
	# before the date guards so a retry after success answers already_ran.
	# an End of Day draft (status Draft) is the wizard's progress for the
	# date, not a closed day
	done = frappe.db.get_value(
		"Night Audit Run",
		{"property": property, "business_date": business_date,
		 "status": ("!=", "Draft")}, "name")
	if done:
		return {"already_ran": True, "audit": done}
	draft_name = frappe.db.get_value(
		"Night Audit Run",
		{"property": property, "business_date": business_date,
		 "status": "Draft"}, "name")
	# The audit only ever closes the property's current business date. A
	# different date would post into a closed day or skip days, and then
	# set the business date to that date + 1.
	if getdate(business_date) != getdate(current):
		frappe.throw(frappe._("Night audit can only close the current business date "
		               "({0}).").format(current))
	# A day can't be closed before it has happened. Without this, repeated
	# clicks rolled the business date into the future and charged in-house
	# guests a room night (and no-shows a fee) per click.
	if getdate(business_date) > getdate(nowdate()):
		frappe.throw(frappe._("Business date {0} is already ahead of today ({1}). "
		               "Night audit for it can run once that day has "
		               "started.").format(business_date, nowdate()))

	# the checklist, as it stands before anything is posted
	from kamra import night_audit as na
	run_at = audit_clock(property)
	# guests still in past their departure, with na_auto_extend on, stay one
	# more night before the checklist and the posting run (so it is posted)
	extended = na.auto_extend_departures(property, business_date)
	checks = na.run_checks(property, business_date, run_at, by_hand=mode == "manual")
	blockers = na.open_blockers(checks)
	acks: list[dict] = []
	if mode == "manual":
		# acknowledged in the End of Day wizard (each with its own reason)
		drafted = {a["key"]: a for a in na.draft_acknowledgements(draft_name)}
		keys = na.parse_keys(acknowledge)
		missing = [c for c in blockers
		           if c["key"] not in keys and c["key"] not in drafted]
		early = next((c for c in blockers if c.get("early")), None)
		if early:
			na.require_early_close(early, business_date)
			if early in missing:
				frappe.throw(na.early_close_text(early, business_date),
				             title=frappe._("Too early to close the day"))
		if missing:
			frappe.throw(
				frappe._("Night audit is blocked: {0}. Resolve them, or acknowledge "
				         "each with a reason to run anyway.").format(
					"; ".join(f"{c['title']} ({c['count']})" for c in missing)),
				title=frappe._("Night audit pre-checks"))
		fresh = [c for c in blockers if c["key"] not in drafted]
		if fresh and len((note or "").strip()) < 3:
			frappe.throw(frappe._("Give a reason for acknowledging the blocking "
			                      "checks."))
		acks = [drafted[c["key"]] for c in blockers if c["key"] in drafted] + \
			na.acknowledgement_rows(fresh, keys, (note or "").strip())
	elif mode == "scheduled" and blockers:
		from kamra.settings import get_setting
		if get_setting(property, "na_auto_audit_with_blockers") == na.HOLD_AND_ALERT:
			out = na.hold_and_alert(property, business_date, blockers)
			frappe.db.commit()  # nosemgrep: frappe-manual-commit -- scheduler job persists the hold alert per property; reviewed as intentional
			return out
		acks = na.acknowledgement_rows(
			blockers, [c["key"] for c in blockers],
			"Scheduled audit: run and reported as exceptions", by="Administrator",
			auto=True)

	log_lines = []
	folios_opened = charges_posted = no_shows = 0
	amount_posted = Decimal(0)
	no_show_rows: list[dict] = []

	in_house = frappe.get_all(
		"Reservation",
		filters={
			"property": property,
			"status": "Checked In",
			"check_in_date": ("<=", business_date),
			"check_out_date": (">", business_date),
		},
		fields=["name"],
	)
	for row in in_house:
		res = frappe.get_doc("Reservation", row.name)
		if not frappe.db.get_value(
				"Folio", {"reservation": res.name, "folio_type": "Guest"}):
			folio_name = open_folio(res)
			folios_opened += 1
			log_lines.append(f"opened folio {folio_name} for {res.name}")
		if post_room_night(res, business_date):
			charges_posted += 1
			amount_posted += Decimal(str(_nightly_room_rate(res, business_date)))
			log_lines.append(f"posted room night {business_date} for {res.name}")

	# no-shows: closing day D ends D's arrivals too (Opera end of day), so
	# a confirmed stay due on or before the closed date that never checked
	# in is flagged AND charged per the property's policy - on the closed
	# date, like the room nights of the same run. The property's no-show
	# policy (kamra.no_show) can push that a day later, hold late arrivals
	# due on the closed date until the next audit, and waive the fee on OTA
	# bookings (the OTA collects under its own policy).
	from kamra import no_show
	pol = no_show.policy(property)
	cutoff = business_date if pol.timing != no_show.ONE_DAY_LATER \
		else str(add_days(business_date, -1))
	held_late: list[dict] = []
	fees_waived = 0
	stale = frappe.get_all(
		"Reservation",
		filters={
			"property": property,
			"status": "Confirmed",
			"check_in_date": ("<=", cutoff),
		},
		fields=["name"],
		order_by="check_in_date asc, name asc",
	)
	for row in stale:
		res = frappe.get_doc("Reservation", row.name)
		own = no_show.policy_for(res, pol)
		decision = no_show.audit_outcome(res, own, business_date, run_at)
		if decision.outcome == "defer":
			continue
		if decision.outcome == "hold":
			held_late.append({"reservation": res.name,
			                  "guest_name": res.guest_name,
			                  "eta": res.get("eta") or None,
			                  "reason": decision.reason})
			log_lines.append(f"held late arrival: {res.name} ({decision.reason})")
			continue
		ns = apply_no_show(res, own, decision, business_date)
		no_shows += 1
		no_show_rows.append(ns)
		log_lines.append(f"flagged no-show: {row.name}")
		if decision.fee == "waived":
			fees_waived += 1
			log_lines.append(
				f"no-show fee waived for {row.name}: {decision.reason}")
		if ns["fee_amount"]:
			amount_posted += Decimal(str(ns["fee_amount"]))
			log_lines.append(
				f"posted no-show charge {ns['fee_amount']:,.2f} for {row.name}")

	# purge stale waitlist entries - two days after their requested departure; one
	# that holds anything (money, a live link, a group...) stays, and is told
	from frappe.utils import add_days as _add_days
	from kamra.api import purge_stale_waitlist
	purged, kept = 0, []
	for wl in frappe.get_all("Reservation", filters={
			"property": property, "status": "Waitlist",
			"check_out_date": ("<=", _add_days(business_date, -2))}, pluck="name"):
		problem = purge_stale_waitlist(wl)
		if problem:
			kept.append(f"{wl} ({problem})")
		else:
			purged += 1
	if purged:
		log_lines.append(f"purged {purged} stale waitlist entries")
	if kept:
		log_lines.append(f"kept {len(kept)} stale waitlist entries: {'; '.join(kept)}")

	for a in acks:
		log_lines.append(f"acknowledged {a['key']} ({a['count']}) by {a['by']}: "
		                 f"{a['note']}")
	for x in extended:
		log_lines.append(f"extended {x['reservation']} one night" if x["extended"]
		                 else f"could not extend {x['reservation']}: {x.get('error')}")
	unacked = [c for c in blockers if c["key"] not in {a["key"] for a in acks}]
	for c in unacked:
		log_lines.append(f"exception: {c['title']} ({c['count']})")
	from kamra.ledger import restore_missing_entries
	for folio_name in restore_missing_entries(property):
		log_lines.append(f"restored the missing ledger entries of {folio_name}")
	trigger = {"manual": "Manual", "scheduled": "Scheduled"}.get(mode or "", "System")
	summary = {
		"room_charges_posted": charges_posted,
		"amount_posted": float(amount_posted),
		"no_shows_flagged": no_shows,
		"late_arrivals_held": len(held_late),
		"no_show_fees_waived": fees_waived,
		"folios_opened": folios_opened,
		"stays_extended": sum(1 for x in extended if x["extended"]),
		"trigger": trigger,
		"run_by": frappe.session.user,
		"exceptions": len(blockers),
		"notes": (frappe.db.get_value("Night Audit Run", draft_name,
		                              "auditor_notes") if draft_name else None),
	}
	report_pack = None
	for _ in range(2):  # one retry
		try:
			pack = na.build_pack(property, business_date, checks=checks,
			                     acknowledgements=acks, summary=summary,
			                     no_shows=no_show_rows, held_late=held_late)
			report_pack = json.dumps(pack, default=str)
			break
		except Exception:
			from kamra.privacy import guest_traceback
			frappe.log_error(title=f"Night audit pack failed: {property}",
			                 message=guest_traceback(stays=(property, business_date)))
			report_pack = None

	values = {
		"status": "Completed with Warnings" if blockers else "Completed",
		"room_charges_posted": charges_posted,
		"amount_posted": float(amount_posted),
		"no_shows_flagged": no_shows,
		"late_arrivals_held": len(held_late),
		"no_show_fees_waived": fees_waived,
		"folios_opened": folios_opened,
		"run_trigger": trigger,
		"run_by": frappe.session.user,
		"exceptions": len(blockers),
		"acknowledgements": json.dumps(acks) if acks else None,
		"report_pack": report_pack,
		"log": "\n".join(log_lines) or "Nothing to do.",
		"eod_step": 11,
	}
	if draft_name:
		# the wizard's draft becomes the run: its notes and progress stay
		audit = frappe.get_doc("Night Audit Run", draft_name)
		audit.update(values)
		audit.save(ignore_permissions=True)
	else:
		audit = frappe.get_doc({"doctype": "Night Audit Run",
		                        "property": property,
		                        "business_date": business_date, **values})
		audit.insert(ignore_permissions=True)

	# Advance the front-office business date (Opera End of Day roll).
	from kamra.business_date import advance_business_date, ensure_business_date
	ensure_business_date(property)
	new_bd = advance_business_date(property, business_date)
	# the closed date's KPI snapshot (#542), after the roll so its figures
	# are the manager flash's for that date from now on. Never fails the audit.
	try:
		from kamra.reports import write_kpi_snapshot
		write_kpi_snapshot(property, business_date)
	except Exception:
		frappe.log_error(title=f"KPI snapshot failed: {property} {business_date}",
		                 message=frappe.get_traceback(with_context=False))
	# reports scheduled "After night audit" go out once this commits
	frappe.enqueue("kamra.custom_reports.send_after_night_audit",
	               property=property, business_date=business_date,
	               enqueue_after_commit=True)
	from kamra.erpnext_bridge import gl_posting_on
	if gl_posting_on(property):
		# the day's journal entry to ERPNext (#228); a failure never blocks
		frappe.enqueue("kamra.erpnext_bridge.after_night_audit",
		               property=property, business_date=business_date,
		               enqueue_after_commit=True)

	from kamra.savings import log_action
	log_action(
		action_type="night_audit",
		reference_doctype="Night Audit Run",
		reference_name=audit.name,
		property=property,
		minutes_saved=90,
		rationale=f"Posted {charges_posted} room nights, flagged {no_shows} "
		          f"no-shows, held {len(held_late)} late arrivals for "
		          f"{business_date}; business date → {new_bd}",
		agent_name="Night Audit",
		autonomy="Full",
		channel="API",
	)
	if acks and mode == "manual":
		log_action(
			action_type="night_audit_acknowledged",
			reference_doctype="Night Audit Run",
			reference_name=audit.name,
			property=property,
			rationale="Blocking checks acknowledged: "
			          + "; ".join(f"{a['title']} ({a['count']})" for a in acks)
			          + f" - {acks[0]['note']}",
			channel="MCP" if frappe.flags.get("kamra_agent_call") else "Desk",
			after_snapshot=acks,
		)
	from kamra.webhooks import emit_night_audit_closed
	emit_night_audit_closed(property, {
		"audit": audit.name, "status": audit.status,
		"business_date": business_date, "next_business_date": new_bd,
		"room_charges_posted": charges_posted,
		"amount_posted": float(amount_posted), "no_shows_flagged": no_shows,
		"exceptions": len(blockers)})
	frappe.db.commit()  # nosemgrep: frappe-manual-commit -- persists the completed operation before returning to an external/public caller; reviewed as intentional
	return {
		"audit": audit.name,
		"status": audit.status,
		"exceptions": len(blockers),
		"acknowledged": [a["key"] for a in acks],
		"has_pack": bool(report_pack),
		"room_charges_posted": charges_posted,
		"amount_posted": float(amount_posted),
		"no_shows_flagged": no_shows,
		"late_arrivals_held": len(held_late),
		"held_late_arrivals": held_late,
		"no_show_fees_waived": fees_waived,
		"folios_opened": folios_opened,
		"business_date": business_date,
		"next_business_date": new_bd,
	}


# The scheduler closes at most this many overdue days on its own. A
# property further behind gets an alert instead: weeks of unattended room
# nights and no-show fees need a person to check the stays first.
NIGHTLY_CATCH_UP_DAYS = 3


def audit_due_at(property: str, day):
	"""When the automatic audit is due on `day`, on the property's clock:
	night_audit_time plus the grace minutes."""
	from datetime import datetime, timedelta

	from kamra.settings import get_setting
	at = datetime.strptime(get_setting(property, "night_audit_time"), "%H:%M").time()
	grace = int(get_setting(property, "night_audit_grace_minutes") or 0)
	return datetime.combine(getdate(day), at) + timedelta(minutes=grace)


def scheduled_attempt_made(property: str, business_date, local_now, due) -> bool:
	"""The scheduler already tried this business date since today's due
	time and did not close it (held, skipped or failed). It then waits for
	tomorrow or for staff, instead of retrying and alerting every tick. One
	that lost to something saved at the same moment is not an attempt."""
	from kamra.night_audit import LOST_RACE
	since = now_datetime() - (local_now - due)
	tries = frappe.get_all("Night Audit Log", filters={
		"property": property, "run_trigger": "Scheduled",
		"business_date": business_date, "status": ("!=", "Closed"),
		"started_at": (">=", since)}, pluck="message")
	return any(message != LOST_RACE for message in tries)


def nightly_audit_all_properties():
	"""Scheduler entry point, every 15 minutes. For each active property
	with night_audit_auto on, once its local clock is past night_audit_time
	(+ grace) and its business date is before the local calendar date,
	closes ONE business date. A property several days behind catches up
	one day per tick. Each property runs on its own; one failing never
	stops the rest."""
	from kamra.night_audit import record_run
	from kamra.settings import get_setting
	for p in frappe.get_all("Property", filters={"disabled": 0}, pluck="name"):
		try:
			if not get_setting(p, "night_audit_auto"):
				continue
			local_now = audit_clock(p)
			today = local_now.date()
			due = audit_due_at(p, today)
			if local_now < due:
				continue
			bd = frappe.db.get_value("Property", p, "business_date")
			if bd and getdate(bd) >= today:
				continue
			if bd and scheduled_attempt_made(p, bd, local_now, due):
				continue
			# a fresh snapshot, then a row lock on the property: a second
			# worker waits here and then sees the first one's date roll
			frappe.db.commit()  # nosemgrep: frappe-manual-commit -- releases the read snapshot before the per-property lock
			frappe.db.sql("SELECT name FROM `tabProperty` WHERE name = %s FOR UPDATE", p)
			record_run(p, "Scheduled", lambda p=p, today=today: _nightly_audit_property(p, today))
		except Exception:
			from kamra.privacy import guest_traceback
			frappe.log_error(title=f"Night audit failed: {p}",
			                 message=guest_traceback(stays=(p, None)))


def _nightly_audit_property(property: str, today) -> dict | None:
	"""One scheduled attempt: None when there is nothing to do, else what
	happened (a run_night_audit result, or a skip with its reason)."""
	from frappe.utils import date_diff

	from kamra import night_audit as na
	from kamra.business_date import advance_business_date, ensure_business_date

	log = frappe.logger("kamra")
	bd = getdate(ensure_business_date(property))
	if bd >= today:
		log.info(f"Night audit skipped for {property}: business date {bd} "
		         f"is not before today ({today})")
		return None
	# A completed run for the open date whose roll did not stick. Without
	# this every night answered already_ran and the date never moved again.
	# Advance it like recover_stuck_business_date does; nothing is re-posted.
	stuck = na.stuck_business_date(property)
	if stuck:
		bd = getdate(advance_business_date(property, str(bd)))
		msg = (f"Business date was stuck on {stuck['business_date']} "
		       f"(audit {stuck['audit']}), moved to {bd}")
		log.warning(f"Night audit for {property}: {msg}")
		if bd >= today:
			return {"skipped": True, "business_date": stuck["business_date"],
			        "message": msg}
	behind = date_diff(today, bd)
	if behind > NIGHTLY_CATCH_UP_DAYS:
		name = frappe.db.get_value("Property", property, "property_name") or property
		msg = (f"The business date is {bd}, {behind} days behind today. The "
		       f"scheduled night audit only catches up {NIGHTLY_CATCH_UP_DAYS} "
		       f"days on its own. Check in-house stays and arrivals, then close "
		       f"the open days from End of Day.")
		log.warning(f"Night audit not run for {property}: {msg}")
		na.alert_staff(property, ("Hotel Admin", "Finance"),
		               frappe._("Night audit behind - {0}").format(name), f"{name}: {msg}")
		return {"skipped": True, "business_date": str(bd), "message": msg}
	return run_night_audit(property, mode="scheduled")
