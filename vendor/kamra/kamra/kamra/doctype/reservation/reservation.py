# Copyright (c) 2026, HeyKoala and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import add_days, cint, date_diff, flt, formatdate, getdate, now_datetime, today

from kamra import sold_terms
from kamra.panel_language import kept_language
from kamra.reads import once
from kamra.stay_length import assert_stay_length


class InventoryRefused(frappe.ValidationError):
	"""No room left to sell: category sold out, room or villa already taken."""


# The SQL test for "a room type that is not a whole villa" (rt = Room Type).
# One definition shared by the villa <-> room lockout and the member-room
# fallback, so the two can never drift apart.
NON_VILLA_SQL = "(rt.room_category != 'Villa' OR rt.room_category IS NULL)"


def _nights_between(check_in, check_out) -> list[str]:
	"""The stay's nights as YYYY-MM-DD."""
	return [str(getdate(add_days(check_in, i)))
	        for i in range(date_diff(check_out, check_in))]


def _night_basis(doc) -> list[tuple]:
	"""A booking's locked nights, to tell whether a save brought new ones."""
	return sorted((str(getdate(r.stay_date)), round(flt(r.rate), 4),
	               round(flt(r.gst_rate), 2), round(flt(r.get("hand_price")), 2))
	              for r in doc.get("night_rates") or [])


def holds_on_top(res) -> bool:
	"""Whether the total of booking `res` (its document or its row) may hold
	what the bill adds on top of a night (the extra guest, a levy outside the
	prices, a city tax): one priced as a whole, at a hotel whose totals follow
	the dates, with something to add (Reservation.on_top_of_hotel_nights). Not
	one query: a list of many bookings asks this of each (HR-541)."""
	if res.get("auto_price") or not res.get("room_type"):
		return False
	from kamra.pricing import levy_is_percent, rates_include_levy
	prop = frappe.get_cached_doc("Property", res.get("property"))
	taxed = not cint(res.get("levy_exempt")) and (not levy_is_percent(prop) or (
		flt(prop.get("room_levy_percent")) > 0 and not rates_include_levy(res.get("property"))))
	return bool(cint(prop.get("whole_price_follows_dates")) and (flt(res.get("over_capacity_charge")) or taxed))


def lock_property_for_inventory(property: str) -> None:
	"""One inventory decision at a time for this property.

	Category capacity and the villa/room lockout both re-read after this
	returns. A plain SELECT would keep the snapshot from before the wait
	and a second booking would sell a room the first one just took.
	"""
	if property:
		frappe.db.get_value("Property", property, "name", for_update=True)


def refuse_past_check_in(check_in) -> None:
	frappe.throw(
		_("Check-in {0} has already passed. Pick today or a later date.").format(formatdate(check_in)),
		title=_("Check-in date is in the past"),
	)


def ota_live_key(property: str, ota_ref: str) -> str:
	"""Unique key for one live, non-group stay with this OTA reference.

	Group rooming lists share a reference on purpose, so they do not use
	this key. Longer than the field allows, the key is a hash of the same
	pair so the unique index still rejects a duplicate delivery.
	"""
	raw = f"{property}::{(ota_ref or '').strip()}"
	if len(raw) <= 140:
		return raw
	import hashlib
	return hashlib.sha256(raw.encode()).hexdigest()


def is_entire_place(room_type: str | None) -> bool:
	"""An entire-place (whole villa) stay: its room type is Villa-category,
	sold as one unit - the same test validate_villa_lockout uses."""
	return bool(room_type) and frappe.get_cached_value(
		"Room Type", room_type, "room_category") == "Villa"


def uses_member_rooms(property: str, room_type: str | None) -> bool:
	"""True when a whole-villa stay has no Room of its own to assign and
	instead takes the property's member rooms (the hybrid estate). A villa
	type with its own Room records checks in to one of them like any room."""
	return is_entire_place(room_type) and not frappe.db.exists(
		"Room", {"property": property, "room_type": room_type})


def entire_place_rooms(property: str, room_type: str,
                       include_out_of_order: bool = False) -> list[dict]:
	"""The member rooms (name, room_number) a whole-villa stay occupies when
	its villa type has no rooms of its own: every non-villa room on the
	property, mirroring the villa <-> room lockout. Out of Order rooms are
	left out - they are not sold and must not be touched (check-out asks
	for them only to free one that went out of order mid-stay).

	Only safe when this is the property's ONLY Villa type: with two villa
	listings there is no telling which rooms belong to which, so it refuses
	and asks for the rooms to be set up under the villa type."""
	other_villas = frappe.db.count("Room Type", {
		"property": property, "room_category": "Villa",
		"name": ("!=", room_type)})
	if other_villas:
		frappe.throw(
			_("{0} has no rooms of its own and the property has other villa "
			  "types, so Kamra can't tell which rooms it takes. Add Room "
			  "records under {0}, or assign a room before check-in.").format(
				room_type),
			title=_("Villa has no rooms"))
	ooo = "" if include_out_of_order else \
		"AND COALESCE(r.housekeeping_status, '') != 'Out of Order'"
	return frappe.db.sql(  # nosemgrep: frappe-sql-format-injection -- interpolated text is the module constant NON_VILLA_SQL and a fixed clause; the property is bound
		f"""
		SELECT r.name, r.room_number FROM `tabRoom` r
		LEFT JOIN `tabRoom Type` rt ON rt.name = r.room_type
		WHERE r.property = %s
		  AND {NON_VILLA_SQL}
		  {ooo}
		ORDER BY r.room_number
		""", property, as_dict=True)


# Statuses that hold a room (kamra.reservation_state.LIVE_STATUSES), as SQL.
_LIVE_SQL = "('Confirmed', 'Checked In', 'Held', 'Pending Payment')"


def villa_lockout_bookings(property: str, room_type: str | None, check_in,
                           check_out, exclude: str | None = None,
                           limit: int | None = None,
                           for_update: bool = False) -> list[dict]:
	"""Live reservations on the OTHER side of the villa <-> room lockout that
	overlap [check_in, check_out): for a whole-villa type, any booked
	non-villa (member) room; for any other type, a booked whole villa.

	The one query behind both the write-time guard (validate_villa_lockout)
	and every availability read (desk, booking engine, ARI push), so what
	Kamra refuses to book and what it offers for sale can never disagree.
	A property with no villa type never matches (the join finds nothing)."""
	if not room_type:
		return []
	side = NON_VILLA_SQL if is_entire_place(room_type) \
		else "rt.room_category = 'Villa'"
	return frappe.db.sql(  # nosemgrep: frappe-sql-format-injection -- interpolated text is module constants (_LIVE_SQL, NON_VILLA_SQL) or a fixed clause; every value is bound
		f"""
		SELECT r.name, r.check_in_date, r.check_out_date FROM `tabReservation` r
		LEFT JOIN `tabRoom Type` rt ON r.room_type = rt.name
		WHERE r.property = %(property)s
		  AND r.name NOT IN %(names)s
		  AND r.status IN {_LIVE_SQL}
		  AND {side}
		  AND r.check_in_date < GREATEST(%(check_out)s, DATE_ADD(%(check_in)s, INTERVAL 1 DAY))
		  AND GREATEST(r.check_out_date, DATE_ADD(r.check_in_date, INTERVAL 1 DAY)) > %(check_in)s
		ORDER BY r.check_in_date
		{"LIMIT %d" % int(limit) if limit else ""}
		{" FOR UPDATE" if for_update else ""}
		""",
		{
			"property": property,
			# one reservation's name, or several (the rooms of one booking made together)
			"names": tuple(exclude) if isinstance(exclude, (list, tuple, set)) and exclude
			else (exclude or "new",),
			"check_in": check_in,
			"check_out": check_out,
		},
		as_dict=True,
	)


def villa_lockout_conflict(property: str, room_type: str | None, check_in,
                           check_out, exclude: str | None = None,
                           for_update: bool = False) -> str | None:
	"""The reservation that stops `room_type` selling for the stay under the
	villa <-> room lockout, or None when it is free to sell."""
	rows = villa_lockout_bookings(property, room_type, check_in, check_out,
	                              exclude=exclude, limit=1, for_update=for_update)
	return rows[0].name if rows else None


def villa_locked_nights(property: str, room_type: str | None, start,
                        end) -> set[str]:
	"""The nights in [start, end) on which `room_type` cannot sell because
	the other side of the villa <-> room lockout is booked."""
	from frappe.utils import add_days, getdate
	locked: set[str] = set()
	lo, hi = getdate(start), getdate(end)
	for b in villa_lockout_bookings(property, room_type, start, end):
		ci, co = getdate(b.check_in_date), getdate(b.check_out_date)
		co = max(co, getdate(add_days(ci, 1)))  # day-use holds its date
		d = max(ci, lo)
		while d < co and d < hi:
			locked.add(str(d))
			d = getdate(add_days(d, 1))
	return locked


def countable_rooms(property: str, room_type: str) -> int:
	"""The rooms of a type there are to sell, as the capacity guard counts
	them. A whole-villa type with no rooms of its own is one thing to sell:
	the property. Any other type with no rooms is not set up yet (0)."""
	return frappe.db.count("Room", {"room_type": room_type}) \
		or int(uses_member_rooms(property, room_type))


def overbooking_allowance(property: str, room_type: str) -> float:
	"""The % a type may sell above its rooms: its own, else the property's.
	Read from the database, not the document cache: enforcement must see the
	committed value."""
	return float(frappe.db.get_value("Room Type", room_type, "overbooking_pct") or 0) \
		or float(frappe.db.get_value("Property", property, "overbooking_pct") or 0)


def rooms_out_of_sale(room_type: str, dates: list[str]) -> dict[str, int]:
	"""Rooms of this type that can't be sold on each night: Out of Order,
	or held by an active Room Block. A stay already sitting in one of
	those rooms is still counted as sold, so this can over-count by one
	for a guest in house in a room marked Out of Order mid-stay; that
	errs on refusing a booking, never on overbooking."""
	rooms = frappe.get_all("Room", filters={"room_type": room_type},
	                       fields=["name", "housekeeping_status"])
	if not rooms:
		return {d: 0 for d in dates}
	ooo = {r.name for r in rooms if r.housekeeping_status == "Out of Order"}
	blocks = frappe.get_all("Room Block", filters={
		"room": ("in", [r.name for r in rooms]),
		"block_status": "Active",
		"from_date": ("<=", dates[-1]), "to_date": (">", dates[0])},
		fields=["room", "from_date", "to_date"])
	# a block holds its nights [from_date, to_date)
	return {d: len(ooo | {b.room for b in blocks
	                      if str(b.from_date) <= d < str(b.to_date)})
	        for d in dates}


_DELETING = "kamra_deleting_reservation"


def delete_for_good(name: str) -> None:
	"""Delete a booking past Reservation.on_trash: only for api._delete_whole, once
	the rules of api.delete_reservation hold."""
	frappe.flags[_DELETING] = name
	try:
		frappe.delete_doc("Reservation", name, ignore_permissions=True, force=True)
	finally:
		frappe.flags[_DELETING] = None


class Reservation(Document):
	def autoname(self):
		# RES-<year>-00001, the year being the property's financial year, so
		# the count restarts in April in India and in January elsewhere
		from frappe.model.naming import make_autoname

		from kamra.localization import financial_year, pack_for
		prefix = f"RES-{financial_year(pack_for(self.property), today())}-"
		# a year's counter is seeded once, after the highest number that year
		# already has. Plain reads: an INSERT ... SELECT would hold shared
		# locks on Reservation rows and deadlock two bookings saved at once.
		if not frappe.db.sql("SELECT 1 FROM `tabSeries` WHERE name = %s", prefix):
			top = frappe.db.sql(
				"""SELECT MAX(CAST(SUBSTRING(name, %s) AS UNSIGNED))
				   FROM `tabReservation` WHERE name LIKE %s""",
				(len(prefix) + 1, f"{prefix}%"))[0][0]
			frappe.db.sql("INSERT IGNORE INTO `tabSeries` (name, current) VALUES (%s, %s)",
			              (prefix, int(top or 0)))
		self.name = make_autoname(f"{prefix}.#####")

	def insert(self, *args, **kwargs):
		"""Insert, and report a taken OTA reference as DuplicateEntryError.

		The unique index on ota_live_key is what stops two deliveries of one
		OTA booking. Frappe turns that collision into UniqueValidationError
		inside db_insert, before the caller sees it. create_booking and the
		channel manager catch DuplicateEntryError and hand back the stay that
		won, so translate just this key."""
		try:
			return super().insert(*args, **kwargs)
		except frappe.UniqueValidationError as exc:
			if self.ota_live_key and "ota_live_key" in str(exc):
				raise frappe.DuplicateEntryError(self.ota_live_key) from exc
			raise

	def _sync_ota_live_key(self):
		"""Set the unique live-stay key, or clear it when this stay no
		longer claims the reference. An older duplicate left in place by
		the patch keeps a blank key so editing it is still possible."""
		ref = (self.ota_ref or "").strip()
		desired = None
		if ref and (self.status or "") != "Cancelled" and not self.group_booking:
			desired = ota_live_key(self.property, ref)
		if desired and self.name and not self.is_new():
			other = frappe.db.get_value("Reservation", {"ota_live_key": desired}, "name")
			if other and other != self.name:
				self.ota_live_key = None
				return
		self.ota_live_key = desired

	def after_insert(self):
		# every booking gets a pre-arrival check-in link
		self.db_set(
			"precheckin_token", frappe.generate_hash(length=24),
			update_modified=False,
		)
		# the rooms of one web booking use its voucher once: public_api.book_rooms
		# takes that use itself, once they are all saved
		if self.voucher and not frappe.flags.kamra_voucher_used_once:
			from kamra.pricing import consume_voucher_use
			consume_voucher_use(self.voucher)
		# WhatsApp booking confirmation - enqueued so a booking never
		# waits on Meta; skipped entirely unless the property connected
		# its own number (Channel Provider Connection, Meta Business)
		if self.status == "Confirmed":
			from kamra import whatsapp
			if whatsapp.has_connection(self.property):
				frappe.enqueue(
					"kamra.whatsapp.notify_booking_confirmed",
					reservation=self.name, queue="short",
					enqueue_after_commit=True)
		# ADR-009: open deposit liability when property policy requires one.
		try:
			from kamra.deposit import ensure_deposit_for_reservation
			ensure_deposit_for_reservation(self)
		except frappe.QueryDeadlockError:
			raise  # the whole transaction is gone, this booking included
		except Exception:
			from kamra.privacy import guest_traceback
			frappe.log_error(title="Security deposit ensure failed", message=guest_traceback(self))

	def validate_type_capacity(self):
		"""Room-type capacity with a controlled overbooking allowance.

		The room-level overlap guard below stops physical double-booking;
		this stops UNASSIGNED bookings quietly over-selling a category. The
		allowance (room type override, else property-wide, default 0%) is a
		revenue-management decision made in Settings - never implicit.
		"""
		# waitlisted / inquiry stays hold no inventory
		from kamra.reservation_state import holds_inventory
		if not holds_inventory(self.status):
			return
		if self.flags.kamra_oversell:
			return  # a guest in house keeps the room (channel_manager._apply_change)
		# also skip classic non-inventory statuses not in LIVE
		if self.status in ("Cancelled", "No Show", "Checked Out", "Waitlist"):
			return
		# Serialize bookings of a category, even before a room is assigned.
		# The property lock in validate() is already held; this lock orders
		# category checks. The count below is a locking read so it sees a
		# booking that committed while this one waited.
		frappe.db.get_value("Room Type", self.room_type, "name", for_update=True)
		total = countable_rooms(self.property, self.room_type)
		if not total:
			return  # setup-time bookings before rooms exist
		if uses_member_rooms(self.property, self.room_type) \
				and not self._takes_new_inventory():
			# only new inventory holds a whole villa with no rooms to this:
			# stays already saved over each other can still be checked in,
			# edited and cancelled
			return
		pct = overbooking_allowance(self.property, self.room_type)
		from frappe.utils import add_days, date_diff
		nights = max(1, date_diff(self.check_out_date, self.check_in_date))
		dates = [str(add_days(self.check_in_date, i))
		         for i in range(min(int(nights), 366))]
		# a night this stay already holds is counted already: refusing it frees
		# nothing, and a type sold over its rooms could not be checked in, cut
		# short or given a note
		before = self._nights_held_before()
		dates = [d for d in dates if d not in before]
		if not dates:
			return
		# rooms a confirmed group block holds back (until its cutoff) are
		# not for general sale; a pickup books against its own block. Only
		# a stay taking NEW inventory is held to this - a block made after
		# a booking never stops that booking being edited.
		# Out of order and blocked rooms are not for sale either, on the
		# nights this stay newly takes
		held, out = {}, {}
		if self._takes_new_inventory():
			from kamra.group_blocks import block_hold_by_night
			held = block_hold_by_night(self.property, self.room_type, dates,
			                           for_group=self.group_booking, for_update=True)
			out = rooms_out_of_sale(self.room_type, dates)
		for d in dates:
			cnt = len(frappe.db.sql(
				"""SELECT name FROM `tabReservation`
				   WHERE room_type = %(rt)s AND name != %(name)s
				     AND status IN ('Confirmed', 'Checked In', 'Held', 'Pending Payment')
				     AND check_in_date <= %(d)s
				     AND GREATEST(check_out_date,
				                  DATE_ADD(check_in_date, INTERVAL 1 DAY)) > %(d)s
				   FOR UPDATE""",
				{"rt": self.room_type, "name": self.name or "new", "d": d},
			))
			hold = held.get(d, 0)
			rooms = total - out.get(d, 0)
			limit = int(rooms * (1 + pct / 100))
			if cnt + hold + 1 > limit:
				self.flags.kamra_full_night = d  # room_swap says it with the guest's name
				from kamra.localization import percent_text
				from kamra.notifications import room_type_name
				name, day = room_type_name(self.room_type), formatdate(d, "dd/MM/yyyy")
				if hold:
					frappe.throw(
						_("{0} is sold out for {1}: {2} of {3} rooms sold and "
						  "{4} held for group blocks until their cutoff.").format(
							name, day, cnt, rooms, hold),
						title=_("Held for a group"), exc=InventoryRefused)
				if out.get(d):
					frappe.throw(
						_("{0} is sold out for {1}: {2} of {3} sellable rooms sold "
						  "({4} out of order or blocked).").format(
							name, day, cnt, rooms, out[d]),
						title=_("Overbooking limit"), exc=InventoryRefused)
				frappe.throw(
					_("{0} is sold out for {1}: {2} of {3} rooms sold and "
					  "the overbooking allowance ({4}%) is used up.").format(
						name, day, cnt, rooms, percent_text(pct)),
					title=_("Overbooking limit"), exc=InventoryRefused)

	def _nights_held_before(self) -> set[str]:
		"""Nights this stay already held in this room type before this save:
		they are not checked against its capacity again. Nor are the ones the
		guest it swaps rooms with leaves it (kamra.room_swap): nothing is sold."""
		from frappe.utils import add_days

		from kamra.reservation_state import holds_inventory
		old = None if self.is_new() else self.get_doc_before_save()
		if not old or old.room_type != self.room_type or not holds_inventory(old.status):
			return set(self.flags.kamra_room_swap or ())
		n = max(1, date_diff(old.check_out_date, old.check_in_date))
		return {str(add_days(old.check_in_date, i)) for i in range(min(int(n), 366))}

	def _takes_new_inventory(self) -> bool:
		"""True when this save starts holding rooms it did not hold before:
		a new live booking, one entering a live status, or a change of
		dates / room type."""
		from kamra.reservation_state import holds_inventory
		if self.is_new():
			return True
		old = self.get_doc_before_save()
		if not old or not holds_inventory(old.status):
			return True
		return (str(old.check_in_date), str(old.check_out_date), old.room_type) \
			!= (str(self.check_in_date), str(self.check_out_date), self.room_type)

	def on_trash(self):
		"""A booking goes only by «Delete reservation» (api.delete_reservation), which
		checks that nothing hangs from it and takes its empty bill and dead links
		with it (D-HR-159), or by the night audit's purge of stale waitlist entries
		(delete_for_good): not by the Desk nor Frappe's own API, whatever the role's
		delete right. Administrator still can."""
		if frappe.session.user == "Administrator" or frappe.flags.get(_DELETING) == self.name:
			return
		frappe.throw(_("A booking is deleted with Delete reservation, on the booking: it checks first that "
		               "nothing hangs from it."), frappe.PermissionError)

	def validate(self):
		# Before any other inventory lock, so villa vs room and category
		# capacity take this row in the same order as booking and accept.
		if self.property:
			lock_property_for_inventory(self.property)
		self._sync_ota_live_key()
		if self.get("booked_check_out_date") and getdate(self.check_out_date) \
				>= getdate(self.booked_check_out_date):
			# extended back to (or past) the booked date: no longer leaving early
			self.booked_check_out_date = None
			self.early_departure_reason = None
		self.validate_dates()
		self._check_out_only_through_check_out()
		self.validate_past_check_in()
		self.nights = date_diff(self.check_out_date, self.check_in_date)
		self.validate_minimum_nights()
		self.validate_status_transition()
		self.validate_blacklist()
		self.validate_occupancy()
		self.validate_room_belongs_to_type()
		self.validate_no_overlap()
		self.validate_itinerary_leg()
		self.validate_room_vacant()
		self.validate_villa_lockout()
		self.validate_type_capacity()
		self.validate_cancellation_path()
		self.apply_negotiated_rate_plan()
		self.keep_hand_set_nights()
		self.split_held_nights_again()
		self.follow_new_dates()  # see whole_price_change
		self.apply_pricing()
		self.tax_extra_guests()
		self.stamp_room_assignment()
		sold_terms.stamp(self)

	def tax_extra_guests(self):
		"""An agreed extra-guest charge put on, changed or taken off a booking sold
		at a whole price. The charge is apart from that price (folio.beyond_total),
		but where the country taxes by the guest's document its tax is in the
		booking's, as when it was booked with it: it comes in or goes out with the
		charge. A total written in the same save stands."""
		was = self.get_doc_before_save()
		if not was or self.get("auto_price") or not flt(self.tax_amount) \
				or flt(self.over_capacity_charge) == flt(was.over_capacity_charge) \
				or flt(self.amount_after_tax) != flt(was.amount_after_tax):
			return
		from kamra.localization import asks_residence, pack_for
		if not asks_residence(pack_for(self.property)):
			return
		more = flt(self.over_capacity_charge) - flt(was.over_capacity_charge)
		tax = self._money_digits(sum(more * flt(r.gst_rate) / 100 for r in self.stay_night_rows()))
		self.tax_amount = self._money_digits(flt(self.tax_amount) + tax)
		self.amount_after_tax = self._money_digits(flt(self.amount_after_tax) + tax)

	def stamp_room_assignment(self):
		"""Who put the guest in this room, and when. Every writer that
		changes the room (booking, allocator, check-in, room move, upgrade)
		goes through this save, so the record follows the room: a later move
		is stamped with whoever made it."""
		old = None if self.is_new() else self.get_doc_before_save()
		if self.room and self.room != (old.room if old else None):
			self.room_assigned_by = frappe.session.user
			self.room_assigned_at = now_datetime()

	def apply_negotiated_rate_plan(self):
		"""A new booking for a company with no rate plan of its own takes
		the plan the company negotiated. Stored on the booking, so the quote,
		the locked night rates and every folio night agree on it. Only new
		bookings: a confirmed stay is never re-priced by a contract change."""
		if not self.is_new() or self.rate_plan or not self.get("company"):
			return
		from kamra.pricing import negotiated_rate_plan
		plan = negotiated_rate_plan(self.property, self.company)
		if plan:
			self.rate_plan = plan

	def validate_minimum_nights(self):
		"""Property.minimum_nights is a hard floor for overnight stays, and the
		stay rules of the dates (seasons and Channel Restrictions) apply on
		top. A platform booking is never refused: the platform already sold
		it, so a new one that breaks a rule says so in its notes. The booking
		page is refused on any rule; the front desk on the minimum stay, and
		only warned on the others (it can book over them). A stay the desk
		agreed below the minimum in New booking (`short_stay`, D-HR-202) is never
		refused on it, that day nor when it is changed later; it is when the guest
		is the one asking for the dates (flags.guest_asks_dates). Two bookings that
		swap rooms sell no night: a rule set after they were made does not stop
		them (kamra.room_swap)."""
		self._settle_short_stay()
		if self.flags.kamra_room_swap:
			return
		if self.status in ("Cancelled", "No Show", "Checked Out", "Inquiry", "Quoted"):
			return
		# day-use is nights == 0; min nights applies to overnight only
		nights = date_diff(self.check_out_date, self.check_in_date)
		if nights <= 0:
			return
		min_n = cint(frappe.db.get_value(
			"Property", self.property, "minimum_nights") or 1)
		from kamra.pricing import stay_season_rules

		def stay_rules():
			return stay_season_rules(self.property, self.check_in_date,
			                         self.check_out_date, self.room_type,
			                         self.get("rate_plan"))

		if self.source == "OTA":
			if self.is_new():
				self._note_platform_outside_stay_rules(stay_rules(), nights, min_n)
			return
		if self._in_house_not_longer():
			return  # the rules are for selling nights, not for letting a guest leave
		short = bool(cint(self.get("short_stay")) and not self.flags.get("guest_asks_dates"))
		if min_n > 1 and nights < min_n and not short:
			frappe.throw(
				_("This property requires a stay of at least {0} nights.").format(
					min_n),
				title=_("Minimum stay"),
			)

		# A date rule set after the booking was made does not refuse a later,
		# unrelated save (a check-in, a note): only a new stay or new dates.
		if not (self.is_new() or any(self.has_value_changed(f) for f in (
				"check_in_date", "check_out_date", "room_type", "rate_plan"))):
			return
		rules = stay_rules()
		# Peak dates can ask for longer than the property's own floor - a
		# two-night minimum over New Year, say - and the rule lives on the
		# Season that already prices those nights.
		if rules["minimum_nights"] > nights and not short:
			# the name of the season is the hotel's own: a guest (the booking
			# page, or one asking for other dates) is not told it
			for_guest = self.source == "Website" or self.flags.get("guest_asks_dates")
			named = not for_guest and rules.get("minimum_rule") == rules["season"] and rules["season"]
			frappe.throw(
				_("{0} needs a stay of at least {1} nights.").format(named, rules["minimum_nights"]) if named
				else _("These dates need a stay of at least {0} nights.").format(rules["minimum_nights"]),
				title=_("Minimum stay"),
			)
		# Rate Restrictions (#530), checked when what is sold changes (the
		# returns above: never for a channel booking, only for a new stay or
		# new dates). Upstream's own rules refuse the desk too (HR-319).
		from kamra.pricing import assert_stay_restrictions
		assert_stay_restrictions(self.property, self.room_type, self.rate_plan,
		                         self.check_in_date, self.check_out_date, short)
		broken = _closed_stay_rules(rules, nights, self.check_in_date, self.check_out_date)
		if not broken:
			return
		if self.source == "Website":
			frappe.throw(" ".join(broken), title=_("Stay restrictions"))
		frappe.msgprint(
			_("These dates break a stay restriction: {0} Saved anyway.").format(" ".join(broken)),
			title=_("Stay restrictions"), indicator="orange")

	def _settle_short_stay(self):
		"""`short_stay` on a new booking is the desk's word that fewer nights than
		the minimum are fine: it stays only where a minimum is really in the way
		(pricing.is_short_stay), so any other booking is held to it later, as always.
		A platform's booking needs none: it is never refused."""
		if not self.is_new() or not cint(self.get("short_stay")):
			return
		from kamra.pricing import is_short_stay
		self.short_stay = cint(self.source != "OTA" and bool(self.room_type) and is_short_stay(
			self.property, self.room_type, self.get("rate_plan"), self.check_in_date,
			self.check_out_date, self.get("company")))

	def _in_house_not_longer(self) -> bool:
		"""A guest in house whose stay ends when it did or before, and is sold as
		it was."""
		before = None if self.is_new() else self.get_doc_before_save()
		return bool(before and before.status == self.status == "Checked In"
		            and getdate(before.check_in_date) == getdate(self.check_in_date)
		            and getdate(before.check_out_date) >= getdate(self.check_out_date)
		            and before.room_type == self.room_type
		            and (before.rate_plan or "") == (self.rate_plan or ""))

	@kept_language()
	def _note_platform_outside_stay_rules(self, rules: dict, nights: int, floor: int):
		"""One line in a new platform booking's notes naming the stay rules it
		breaks - the platform already sold it, so it is never refused."""
		broken = []
		minimum = max(rules["minimum_nights"], floor if floor > 1 else 0)
		if nights < minimum:
			broken.append(_("minimum stay of {0} nights").format(minimum))
		if rules.get("closed_to_arrival"):
			broken.append(_("closed to arrival"))
		if rules.get("closed_to_departure"):
			broken.append(_("closed to departure"))
		if rules.get("stop_sell"):
			broken.append(_("stop sell"))
		if rules.get("max_stay") and nights > rules["max_stay"]:
			broken.append(_("maximum stay of 1 night") if int(rules["max_stay"]) == 1
			              else _("maximum stay of {0} nights").format(rules["max_stay"]))
		if not broken:
			return
		line = _("Booked by {0} outside the stay rules: {1}").format(
			self.channel or "OTA", ", ".join(broken))
		if line not in (self.special_requests or ""):
			self.special_requests = "\n".join(s for s in (self.special_requests, line) if s)

		# Rate Restrictions (#530), checked when what is sold changes. A
		# channel booking is never refused here: the channel manager applied
		# the same restrictions (they go out with ARI), and refusing an OTA
		# booking loses it.
		if self.get("source") != "OTA" and (self.is_new() or any(
				self.has_value_changed(f) for f in (
					"check_in_date", "check_out_date", "room_type", "rate_plan"))):
			from kamra.pricing import assert_stay_restrictions
			assert_stay_restrictions(self.property, self.room_type, self.rate_plan,
			                         self.check_in_date, self.check_out_date)

	def validate_status_transition(self):
		if self.is_new():
			return
		old = self.get_doc_before_save()
		if not old:
			return
		from kamra.reservation_state import assert_transition
		assert_transition(old.status, self.status)
	def validate_cancellation_path(self):
		"""Cancellations must go through cancel_reservation so the
		property's cancellation policy is applied (or knowingly waived) —
		flipping the status field would silently skip the fee."""
		if self.is_new() or frappe.flags.kamra_cancelling:
			return
		old = self.get_doc_before_save()
		if old and old.status != "Cancelled" and self.status == "Cancelled":
			frappe.throw(_(
				"Use the Cancel action (or the cancel_reservation API) so "
				"the cancellation policy is applied."))

	def validate_occupancy(self):
		"""A room only sleeps so many. Checked when the party or room type
		changes — legacy over-capacity stays can still check out."""
		if not self.room_type or self.flags.kamra_platform_sold:
			return  # sold already: the desk is told (channel_manager._let_in)
		old = None if self.is_new() else self.get_doc_before_save()
		if old and (
			cint(old.adults), cint(old.children), cint(old.get("over_capacity_guests")),
			cint(old.get("infants")), old.room_type,
		) == (cint(self.adults), cint(self.children),
		      cint(self.get("over_capacity_guests")), cint(self.get("infants")),
		      self.room_type):
			return
		adults = cint(self.adults)
		# infants stay free and sleep with their parents - they take no bed
		children = max(0, cint(self.children) - cint(self.get("infants")))
		extra = max(0, cint(self.get("over_capacity_guests")))
		if adults < 1:
			frappe.throw(_("A stay needs at least one adult."),
				title=_("Room capacity"))
		cap = frappe.db.get_value(
			"Room Type", self.room_type,
			["adults_capacity", "children_capacity", "room_type_name",
			 "max_extra_beds", "max_total_occupants"],
			as_dict=True,
		) or frappe._dict()
		cap_a, cap_c = cint(cap.adults_capacity), cint(cap.children_capacity)

		# A room can take a few more than it sleeps comfortably, by
		# arrangement - a family with one more child, a group happy to share.
		# The desk books them as extra guests on top of a full room; older
		# bookings and API callers may still count them inside adults or
		# children (with over_capacity_guests then naming those same people,
		# so the two are never added). Either way it is a decision someone
		# signs their name to, so it needs a reason and stops at the extra
		# beds the room type allows.
		from kamra.pricing import capacity_overflow
		above, beds = capacity_overflow(cap, adults, children, extra)
		stated = (self.get("over_capacity_reason") or "").strip()
		allowance = beds if stated else 0
		if beds and above and not stated:
			frappe.throw(_(
				"{0} sleeps {1}. Up to {2} more can be booked by arrangement "
				"- give a reason on the booking to record who agreed it."
			).format(cap.room_type_name or self.room_type, cap_a, beds),
				title=_("Over room capacity"))

		over = []
		if above > allowance:
			if extra:
				over.append(_("{0} extra guests (max {1})").format(above, allowance))
			if cap_a and adults > cap_a + allowance:
				over.append(_("{0} adults (max {1})").format(
					adults, cap_a + allowance))
			if cap_c and children > cap_c + allowance:
				over.append(_("{0} children (max {1})").format(
					children, cap_c + allowance))
			if not over:
				over.append(_("{0} guests above what it sleeps (max {1})").format(
					above, allowance))
		if over:
			frappe.throw(_(
				"{0} can't sleep {1}. Reduce the party, pick a bigger room "
				"type, or book additional rooms — use a Group Booking for "
				"large parties."
			).format(cap.room_type_name or self.room_type, " {} ".format(_("and")).join(over)),
				title=_("Over room capacity"))

	def validate_dates(self):
		old = self.get_doc_before_save()
		# a platform already sold its stay: it comes in, or changes, whatever its length
		if self.source != "OTA" and (not old or (getdate(old.check_in_date), getdate(old.check_out_date)) != (
				getdate(self.check_in_date), getdate(self.check_out_date))):
			assert_stay_length(self.check_in_date, self.check_out_date)
		diff = date_diff(self.check_out_date, self.check_in_date)
		if getattr(self, "is_day_use", 0):
			if diff != 0:
				frappe.throw(_("Day-use stays check out the same day."))
		elif diff < 1:
			frappe.throw(_("Check-out must be after check-in."))

	def validate_past_check_in(self):
		"""Check-in cannot be before calendar today for sellable stays.

		- New bookings with a past check-in are rejected.
		- Edits that *change* check-in to a past date are rejected (so desk
		  cannot quietly backdate Confirmed / Held / Checked In stays).
		- Saving an in-house stay without changing dates stays allowed —
		  arrival already happened, the nights are historical.
		- Cancelled / No Show are exempt (not inventoriable).
		- Walk-in catch-up, seeding, and imports set flags.allow_past_check_in
		  (or ignore_validate on history import).
		- What a platform sold gets in late; the desk is told
		  (channel_manager._let_in).
		"""
		if self.flags.get("allow_past_check_in") or self.flags.kamra_platform_sold:
			return
		if self.status in ("Cancelled", "No Show"):
			return
		from kamra.business_date import hotel_today
		if date_diff(hotel_today(self.property, today()), self.check_in_date) <= 0:
			return  # tonight is on sale until the hotel closes its day
		if not self.is_new():
			old = self.get_doc_before_save()
			if old and date_diff(old.check_in_date, self.check_in_date) == 0:
				return
		refuse_past_check_in(self.check_in_date)

	def validate_blacklist(self):
		if not self.guest or not self.is_new():
			return
		# a platform's sale to a listed guest waits as a request: whoever accepts it decides
		if self.flags.kamra_platform_sold and self.status == "Requested":
			return
		# a Hotel Admin confirmed this one guest, with a reason (api._blacklist_gate)
		if frappe.flags.get("kamra_blacklist_override") == self.guest:
			return
		flagged, reason = frappe.db.get_value(
			"Guest", self.guest, ["blacklisted", "blacklist_reason"]
		) or (0, None)
		if flagged:
			from kamra.authz import can_see_guest, hidden_blacklist_message
			# reached by a typed phone number, or by the anonymous booking page
			# running as the agent (public_api.book)
			if frappe.flags.get("kamra_public_booking") or not can_see_guest(self.guest):
				frappe.throw(hidden_blacklist_message(), title=_("Blacklisted guest"))
			frappe.throw(
				_("Guest {0} is blacklisted{1}. Remove the flag on the guest "
				  "profile to book.").format(
					self.guest_name or self.guest,
					f" — {reason}" if reason else "",
				),
				title=_("Blacklisted guest"),
			)

	def before_insert(self):
		"""Ages given with a new booking say who is an infant (0 is an age here:
		a baby of a few months). Once sold, an age on the register no longer does."""
		if self.get("occupants"):
			self.infants = max(cint(self.get("infants")), min(
				cint(self.children), self._listed_infants(new=True)))

	def _listed_infants(self, new: bool = False) -> int:
		"""Occupants at or under the room type's free age. A saved row keeps a
		blank age as 0, so there 0 is an age nobody entered."""
		from kamra.pricing import free_child_age
		free = free_child_age(once(("free child age", self.room_type), lambda: frappe.db.get_value(
			"Room Type", self.room_type, ["free_child_age"], as_dict=True)))
		ages = [o.get("age") for o in self.get("occupants") or []]
		return sum(1 for a in ages
		           if a not in (None, "") and (new or cint(a)) and cint(a) <= free)

	def billable_children(self) -> int:
		"""Children who count for the price and a per-person levy: not the
		infants the stay was sold with. An age entered later (the register, at
		check-in) never re-prices a stay sold at the hotel's rates; a stay sold
		at a fixed price has nothing to re-price, so there the ages say how many
		people a night added to it is for."""
		free = cint(self.get("infants"))
		if not cint(self.get("auto_price")):
			free = max(free, self._listed_infants())
		return max(0, cint(self.children) - free)

	def levy_free_children(self) -> int:
		"""Billable children a per-person levy leaves out because they are at or
		under the property's exempt age (`room_levy_child_exempt_age`), going by
		the ages on the stay's occupants. The infants among them are not
		billable already, so they are not taken off twice."""
		age = cint(frappe.db.get_value("Property", self.property, "room_levy_child_exempt_age"))
		if age <= 0 or not self.get("occupants"):
			return 0
		billable = self.billable_children()
		infants = min(cint(self.children) - billable, self._listed_infants())
		exempt = sum(1 for o in self.occupants if 0 < cint(o.age) <= age)
		return min(billable, max(0, exempt - infants))

	def quote_inputs(self) -> dict:
		"""What the pricing engine needs to price this stay as it stands."""
		voucher_code = None
		if self.voucher:
			voucher_code = frappe.db.get_value(
				"Discount Voucher", self.voucher, "voucher_code"
			)
		inputs = {
			"property": self.property,
			"room_type": self.room_type,
			"check_in_date": str(self.check_in_date),
			"check_out_date": str(self.check_out_date),
			"adults": int(self.adults or 0),
			"children": self.billable_children(),
			"meal_plan": self.meal_plan or None,
			"rate_plan": self.rate_plan or None,
			"voucher_code": voucher_code,
			"over_capacity_charge": float(self.get("over_capacity_charge") or 0),
		}
		# only when there are pets, so the rate-lock key of every booking
		# made before pets existed stays the same and nothing re-prices
		if cint(self.get("pets")) > 0:
			inputs["pets"] = cint(self.get("pets"))
		# a fixed-amount voucher one booking of several rooms used once: this
		# room's share of it. Only when set, so every other rate-lock key stays
		if self.voucher and flt(self.get("voucher_share")) > 0:
			inputs["voucher_amount"] = flt(self.get("voucher_share"))
		# same rule: only when set, so existing rate-lock keys stay put
		if flt(self.get("agreed_rate")) > 0:
			inputs["agreed_rate"] = flt(self.get("agreed_rate"))
		if cint(self.get("levy_exempt")):
			inputs["levy_exempt"] = True
		# same rule: only a stay the desk agreed below the minimum (D-HR-202)
		if cint(self.get("short_stay")):
			inputs["short_stay"] = True
		# same rule: only when a child is exempt by age
		if self.levy_free_children():
			inputs["levy_free_children"] = self.levy_free_children()
		# nights the desk priced by hand: only when there are some, so every
		# other booking's rate-lock key stays the same
		hand = self.hand_set_prices()
		if hand:
			inputs["night_prices"] = hand
		# Day-use times only enter the lock key when the stay is same-day:
		# overnight ETA/ETD is display-only and must not re-price.
		if cint(self.get("is_day_use")) or (
				self.check_in_date and self.check_out_date
				and getdate(self.check_in_date) == getdate(self.check_out_date)):
			# HH:MM whether the time came from the desk ("08:00:00") or
			# from the database (a timedelta), so the key does not change
			# when a saved booking is read back
			from kamra.day_use import hhmm
			# only a real HH:MM enters the key; None would change it
			check_in = hhmm(self.get("planned_check_in_time"))
			check_out = hhmm(self.get("planned_check_out_time"))
			if check_in:
				inputs["check_in_time"] = check_in
			if check_out:
				inputs["check_out_time"] = check_out
		return inputs

	def hand_set_prices(self) -> list[dict]:
		"""The nights the desk priced by hand that are still inside the stay,
		as the {date, price} list the quote takes (price as the desk typed it)."""
		if not self.check_in_date or not self.check_out_date:
			return []
		first, last = getdate(self.check_in_date), getdate(self.check_out_date)
		rows = [{"date": str(getdate(r.stay_date)), "price": flt(r.hand_price)}
		        for r in self.get("night_rates") or []
		        if flt(r.get("hand_price")) > 0
		        and first <= getdate(r.stay_date) < last]
		return sorted(rows, key=lambda r: r["date"])

	def keep_hand_set_nights(self):
		"""Prices the nights a desk typed (night_rates rows carrying a
		hand_price, auto_price off): on the first save, quoted with those
		nights; after a date, room-type or party change, the typed nights
		still in the stay are kept and Kamra prices the others. With none
		left the booking goes back to auto pricing."""
		if self.get("auto_price") or not self.room_type:
			return
		if not any(flt(r.get("hand_price")) > 0 for r in self.get("night_rates") or []):
			return  # priced by hand as a whole (OTA total, desk amount)
		inputs = self.quote_inputs()
		key = self.rate_lock_key_for(inputs)
		if self.get("rate_lock_key") == key:
			return
		if not inputs.get("night_prices"):
			if self.is_new():
				frappe.throw(_("None of the nights with a typed price is in this stay."))
			self.auto_price = 1  # apply_pricing re-quotes and re-locks it
			return
		self.apply_quote(self.requote(), key)

	def whole_price_change(self, was_in, was_out) -> dict | None:
		"""What new dates do to a booking priced as a whole (an OTA's total,
		or an amount the desk typed), whose nights are locked on it. It keeps
		that price for the nights it was sold. A night it gains is added to the
		total at what the folio bills for it, and a night it gives up comes off,
		so the booking says what the bill will. A night keeps its row when it
		leaves, so it comes back at the price it was sold at. A night billed
		ahead that the new dates leave out comes off the bill with them
		(api._amend_dates voids its line), so it comes off the total too; one
		that stays on the bill (on an invoiced folio) stays in the total.

		Only a total that is evidently the sum of its nights follows the dates
		(_total_follows_nights); any other is left as it is. `was_in` /
		`was_out` are the dates the total stands for. Returns {rows, back, base,
		tax, discount, nights} (the new night rows, the tax % of each night that
		comes back, the change to the total, the voucher's discount, the stay's
		nights), or None when nothing is to change. Reads only.

		A voucher stays in the price: a night takes its share of the discount
		with it when it leaves and when it comes back, and one the stay gains
		takes the voucher's percentage. A voucher of a fixed amount stays at it."""
		if self.is_new() or self.get("auto_price") or not self.room_type:
			return None
		if not cint(frappe.get_cached_value(
				"Property", self.property, "whole_price_follows_dates")):
			return None  # the hotel keeps a whole-price booking's total as sold
		rows = self.get("night_rates") or []
		if not rows or flt(self.amount_after_tax) <= 0 \
				or any(flt(r.get("hand_price")) > 0 for r in rows):
			return None
		if getdate(was_in) == getdate(was_out) \
				or getdate(self.check_in_date) == getdate(self.check_out_date):
			return None  # day use is priced by its slot
		old, new = _nights_between(was_in, was_out), _nights_between(
			self.check_in_date, self.check_out_date)
		if old == new:
			return None

		from kamra.folio import charged_nights
		from kamra.pricing import room_rate_digits
		# the total holds the nights already billed; those the new dates take off
		# the bill come off it, the others stay in it
		billed = charged_nights(self.name, room_rate_digits(self.property))
		charged = self._nights_left_on_the_bill(billed)
		have = {str(getdate(r.stay_date)): r for r in rows}
		if not self._total_follows_nights(set(old) | set(billed), have):
			return None
		was_held = sorted(d for d in {*old, *billed} if d in have)
		before = {d: have[d] for d in was_held}
		fresh = self._price_added_nights(
			[d for d in new if d not in have and d not in charged])
		have.update({str(r["stay_date"]): frappe._dict(r) for r in fresh})
		# a night that comes back keeps its price; its tax is the one it has now
		# (the guest's document may have been declared while it was out)
		back = {n["date"]: flt(n["gst_rate"]) for n in self._tax_gained_nights([
			{"date": d, "rate": flt(have[d].rate), "gst_rate": flt(have[d].gst_rate)}
			for d in new if d in have and d not in old and d not in charged])}
		for d, gst in back.items():
			have[d] = frappe._dict(stay_date=d, rate=have[d].rate, gst_rate=gst,
			                       meal_amount=have[d].meal_amount)
		gained = [d for d in new if d not in charged
		          and (d not in old or d in {str(r["stay_date"]) for r in fresh})]
		lost = [d for d in sorted({*old, *billed}) if d not in new and d not in charged and d in have]
		base = tax = 0.0
		now_held = [have[d] for d in sorted({*new, *charged}) if d in have]
		discount, was_left, left = flt(self.discount_amount), 1.0, 1.0
		if discount > 0:
			was_left = self._voucher_left(before.values(), discount)
			discount = self._discount_for_dates(before, have, gained, lost)
			left = self._voucher_left(now_held, discount)

		def money(rows, part):
			parts = [self._night_money(row, left=part) for row in rows]
			return sum(b for b, _t in parts), sum(t for _b, t in parts)
		was_total = self._money_digits(sum(money(before.values(), was_left)))
		bare = False
		if flt(self.discount_amount) > 0 or abs(was_total - flt(self.amount_after_tax)) < 0.0005:
			# every night, each side rounded as a total is: a voucher is spread over
			# all of them, and no cent adds up change after change
			for sign, rows, part in ((1, now_held, left), (-1, before.values(), was_left)):
				b, t = money(rows, part)
				whole, b = self._money_digits(b + t), self._money_digits(b)
				base, tax = base + sign * b, tax + sign * (whole - b)
		else:
			# a total without what the bill adds on top of the nights (an OTA's: the extra guest, a levy, charged apart,
			# folio.beyond_total) gives up a night it holds and gets it back without it too. With it, a night given up
			# and then back brought its extra guest into the total, which is what a platform's virtual card pays: the
			# card was asked that charge and the guest, who had paid it apart, got it back at check-out (review 67C).
			# A night new to the booking comes with it, as the folio bills it: no platform sold it
			# (on_top_of_hotel_nights keeps that part off what the platform pays)
			bare = self._sold_bare(before.values(), was_left)
			new_ones = {str(r["stay_date"]) for r in fresh}
			for sign, dates in ((1, gained), (-1, lost)):
				parts = [self._night_money(have[d], on_top=not bare or d in new_ones) for d in dates]
				base, tax = base + sign * sum(b for b, _t in parts), tax + sign * sum(t for _b, t in parts)
		if gained or lost:
			gst = have[(gained or lost)[0]].gst_rate
			count = len(set(new) | set(charged))
			b, t = self._fixed_levy_money(count, gst)
			was_b, was_t = self._fixed_levy_money(len(set(old) | set(billed)), gst)
			if bare:
				# the nights it held have theirs on top of the total; a new one brings its own into it
				was_b, was_t = self._fixed_levy_money(count - len(new_ones & set(gained)), gst)
			base, tax = base + b - was_b, tax + t - was_t
		if lost:
			from kamra.indicator_math import base_of
			# never below what the nights still held were sold at: an OTA total
			# need not hold what the bill adds on top (an extra guest, a levy)
			kept = [self._night_money(have[d], on_top=False, left=left)
			        for d in sorted(set(new) | set(charged)) if d in have]
			floor, floor_base = sum(b + t for b, t in kept), sum(b for b, _t in kept)
			total = flt(self.amount_after_tax)
			if floor and total + base + tax < floor:
				# the breakdown becomes those nights' own: they may carry another
				# tax than the ones given up
				base = floor_base - base_of(self.amount_before_tax, total, self.tax_amount)
				tax = floor - total - base
		return {"rows": fresh, "back": back, "base": base, "tax": tax, "discount": discount,
		        "nights": [have[d] for d in new if d in have]}

	def _sold_bare(self, rows, left: float) -> bool:
		"""Whether the total is the sum of these nights without what the bill adds
		on top of them (_night_parts' `on_top`), and that differs from with it:
		a whole price that left the extra guest and the levy apart."""
		rows = list(rows)
		if not rows:
			return False
		low = self._money_digits(sum(sum(self._night_money(r, on_top=False, left=left)) for r in rows))
		high = self._money_digits(sum(sum(self._night_money(r, left=left)) for r in rows)
		                          + sum(self._fixed_levy_money(len(rows), rows[0].gst_rate)))
		slack = 0.01 * (len(rows) + 1)
		return abs(low - flt(self.amount_after_tax)) <= slack < abs(high - low)

	def on_top_of_hotel_nights(self) -> float:
		"""What the total of a booking priced as a whole holds of what the bill
		adds on top of the nights the platform did not sell (the extra guest, a
		levy outside the prices, a city tax): whole_price_change puts a night
		the hotel added in the total as the folio bills it. That is the guest's,
		never what the platform took. 0 for any other booking, and for a total
		that does not hold it (one that stood still when the dates changed)."""
		if self.is_new() or not holds_on_top(self):
			# nothing goes on top of a night; and not one query: a list of many bookings asks this of each (HR-541)
			return 0.0
		from kamra.pricing import levy_is_percent
		prop = frappe.get_cached_doc("Property", self.property)
		rows = self.stay_night_rows()
		if not rows or any(flt(r.get("hand_price")) > 0 for r in rows):
			return 0.0
		left, gst = self._voucher_left(rows, self.discount_amount), rows[0].gst_rate
		over = [sum(self._night_money(r, left=left)) - sum(self._night_money(r, on_top=False, left=left))
		        for r in rows]
		fixed = not levy_is_percent(prop)  # a city tax per night: only then are the children read
		levy = sum(self._fixed_levy_money(len(rows), gst)) if fixed else 0.0
		if sum(over) + levy < 0.005:
			return 0.0  # nothing on top of any night: what the platform sold is not asked
		# the city tax of the stay less that of the nights the platform sold, when k of them are not its own
		kept = {k: sum(self._fixed_levy_money(len(rows) - k, gst)) if fixed else 0.0 for k in range(1, len(rows) + 1)}

		def on_top(theirs):  # what goes on top of the nights `theirs`, the platform's none of them
			return sum(over[i] for i in theirs) + levy - kept[len(theirs)]

		bare = sum(sum(self._night_money(r, on_top=False, left=left)) for r in rows)
		if not self._may_hold_on_top(rows, over, {k: levy - x for k, x in kept.items()},
		                             flt(self.amount_after_tax) + 0.01 * (len(rows) + 1) - bare):
			# a total that holds no more than its nights (one that never got a night the platform did not sell):
			# what the platform sold is not asked, nor its history read (HR-541)
			return 0.0
		from kamra.channel_manager import _sent_before
		was = _sent_before(self)  # the nights the platform sold, as it sent them or as the booking was keyed in
		sold = set(_nights_between(was["check_in"], was["check_out"]))
		theirs = [i for i, r in enumerate(rows) if str(getdate(r.stay_date)) not in sold]
		if not theirs:
			return 0.0
		more = on_top(theirs)
		if flt(self.amount_after_tax) + 0.01 * (len(rows) + 1) < bare + more:
			return 0.0
		return max(0.0, self._money_digits(more))

	def _may_hold_on_top(self, rows, over: list, levy_off: dict, room: float) -> bool:
		"""Whether `room`, what the total holds over the price of its nights, holds what goes on top of the
		nights the platform did not sell (on_top_of_hotel_nights), whichever they are: the first ones of the stay
		and the last ones, out of the nights it sold. `over`: what goes on top of each of `rows`; `levy_off`, what
		the city tax of k of them adds. Only if it may is the platform asked which nights it sold."""
		days = sorted(range(len(rows)), key=lambda i: getdate(rows[i].stay_date))
		head = [0.0]
		for i in days:
			head.append(head[-1] + over[i])
		n = len(rows)
		for k in range(1, n + 1):  # k nights not sold: p of the first and k - p of the last
			for p in range(k + 1):
				more = head[p] + head[n] - head[n - k + p] + levy_off[k]
				# a hair of slack the other way: added in another order, the sum may differ by a float's noise
				if more <= room + 1e-6 and self._money_digits(more + 1e-6) > 0:
					return True
		return False

	def _nights_left_on_the_bill(self, charged: dict) -> dict:
		"""`charged` (folio.charged_nights) without the nights the new dates
		take off the bill: those out of the stay that api._amend_dates voids
		(folio.void_stay_lines)."""
		if not charged:
			return charged
		from kamra.folio import stay_lines
		going = {str(getdate(ln.night)) for ln in stay_lines(
			self.name, (str(getdate(self.check_in_date)), str(getdate(self.check_out_date))))
			if ln.charge_type == "Room"}
		return {d: n for d, n in charged.items() if d not in going}

	@staticmethod
	def _voucher_left(rows, discount) -> float:
		"""The share of the room and meals of `rows` left once `discount` is off."""
		sold = sum(flt(r.rate) + flt(r.meal_amount) for r in rows)
		return 1 - min(1.0, max(0.0, flt(discount)) / sold) if sold else 1.0

	def _discount_for_dates(self, before: dict, have: dict, gained: list, lost: list) -> float:
		"""The discount of a whole-price booking with new dates: see
		whole_price_change. `before`: the nights its total held."""
		from kamra.folio import voucher_on_new_nights

		def sold(row):
			return flt(row.rate) + flt(row.meal_amount)
		discount, pct = flt(self.discount_amount), voucher_on_new_nights(self)
		total = sum(map(sold, before.values()))
		if pct and total:
			share = min(1.0, discount / total)
			known = {str(getdate(r.stay_date)) for r in self.get("night_rates") or []}
			discount += sum(sold(have[d]) * (share if d in known else pct) for d in gained)
			discount -= sum(sold(have[d]) * share for d in lost)
		else:
			discount = min(discount, total + sum(sold(have[d]) for d in gained)
			               - sum(sold(have[d]) for d in lost))
		return self._money_digits(max(0.0, discount))

	def _money_digits(self, amount: float) -> float:
		"""`amount` in the decimals the booking's currency is billed in."""
		from kamra.ledger import home_currency, round_to
		from kamra.pricing import advance_digits
		# 6 decimals, what a night keeps at most, take the float noise off
		return round_to(round(amount, 6), advance_digits(home_currency(self.property)))

	def _total_follows_nights(self, held, have) -> bool:
		"""Whether the booking's total is the sum of the nights it holds less its
		voucher, with or without what the bill adds on top. False for an amount edited apart
		from its nights, and for a booking whose dates were changed while its
		total stood still (every stored night still adds up to it)."""
		total = flt(self.amount_after_tax)

		def span(dates):
			rows = [have[d] for d in dates if d in have]
			left = self._voucher_left(rows, self.discount_amount)
			low = sum(sum(self._night_money(r, on_top=False, left=left)) for r in rows)
			high = sum(sum(self._night_money(r, left=left)) for r in rows)
			if rows:
				high += sum(self._fixed_levy_money(len(rows), rows[0].gst_rate))
			return len(rows), low, high, 0.01 * (len(rows) + 1)

		count, low, high, slack = span(held)
		if not count or not low - slack <= total <= high + slack:
			return False
		every, low, high, slack = span(have)
		return not (every > count and (abs(total - low) <= slack or abs(total - high) <= slack))

	def _price_added_nights(self, dates: list[str]) -> list[dict]:
		"""Night-rate rows for nights a whole-price booking did not buy, priced
		exactly as the folio bills a night with no locked rate (season,
		occupancy, rate plan, meal plan): the money billed is what it always
		was, and the total now says so."""
		from kamra.folio import _nightly_gst, _nightly_room_rate
		from kamra.pricing import meal_night_net, room_rate_digits
		digits = room_rate_digits(self.property)
		meal = 0.0
		if self.meal_plan:
			mp = frappe.db.get_value(
				"Meal Plan", self.meal_plan,
				["price_per_adult", "price_per_child"], as_dict=True) or {}
			meal = round(float(meal_night_net(
				self.property, mp, self.adults or 1, self.billable_children())), 6)
		nightly = [{"date": d, "rate": round(_nightly_room_rate(self, d), digits),
		            "gst_rate": _nightly_gst(self, d)} for d in sorted(dates)]
		nightly = self._tax_gained_nights(nightly)
		return [{"stay_date": n["date"], "rate": n["rate"],
		         "gst_rate": flt(n["gst_rate"]), "meal_amount": meal,
		         "demand_premium_pct": 0, "hand_price": 0} for n in nightly]

	def _tax_gained_nights(self, nightly: list[dict]) -> list[dict]:
		"""Nights a whole-price booking gains, [{date, rate, gst_rate}], with the
		tax its country pack puts on them. The row a night kept when it left the
		stay has no say in it, so the pack does not see it."""
		if not nightly:
			return nightly
		from kamra.localization import pack_for, quote_stay
		gained, rows = {n["date"] for n in nightly}, self.night_rates
		self.night_rates = [r for r in rows if str(getdate(r.stay_date)) not in gained]
		try:
			return quote_stay(pack_for(self.property), {
				"nightly": nightly, "room_total": sum(n["rate"] for n in nightly)}, self)["nightly"]
		finally:
			self.night_rates = rows

	def whole_price_total(self, change: dict) -> float:
		"""The total of a whole-price booking with whole_price_change on it, in
		the decimals its currency is billed in. The preview and the save both
		show this one."""
		return self._money_digits(flt(self.amount_after_tax) + change["base"] + change["tax"])

	def _night_money(self, row, on_top: bool = True, left: float = 1.0) -> tuple[float, float]:
		"""(before tax, tax) of one locked night (_night_parts)."""
		parts = self._night_parts(row, on_top, left)
		return sum(b for b, _gst in parts), sum(b * gst / 100 for b, gst in parts)

	def _night_parts(self, row, on_top: bool = True, left: float = 1.0) -> list[tuple[float, float]]:
		"""One locked night as [(before tax, tax %)]: the room, its % levy and its
		meal plan. With `on_top`, all the folio bills on the night's own lines:
		also the agreed extra-guest charge, and a % levy that sits outside the
		shown prices. A fixed levy goes by the number of nights
		(_fixed_levy_money). `left`: the share a voucher leaves of the room, its
		levy and the meals; it does not touch the extra-guest charge."""
		from kamra.folio import _fnb_gst, _over_cap_tax_included
		from kamra.pricing import (
			levy_digits,
			levy_is_percent,
			over_capacity_net,
			rates_include_levy,
		)
		prop = frappe.get_cached_doc("Property", self.property)
		pct = 0.0
		if levy_is_percent(prop) and not cint(self.get("levy_exempt")) \
				and (on_top or rates_include_levy(self.property)):
			pct = flt(prop.get("room_levy_percent")) / 100
		gst = flt(row.gst_rate)
		parts = [(flt(row.rate) * left, gst)]
		levy = round(flt(row.rate) * pct, levy_digits(self.property))
		if levy:
			parts.append((levy * left, gst if self._levy_is_taxed() else 0.0))
		over = flt(self.get("over_capacity_charge")) if on_top else 0.0
		if over:
			parts.append((flt(over_capacity_net(
				self.property, over, gst, _over_cap_tax_included(self))), gst))
		meal = flt(row.meal_amount) if self.meal_plan else 0.0
		if meal:
			parts.append((meal * left, flt(_fnb_gst(self.property))))
		return parts

	def _fixed_levy_money(self, nights: int, gst) -> tuple[float, float]:
		"""(before tax, tax) of a fixed levy (city tax per person / night) the
		folio bills over `nights` nights of this stay; nothing for a % levy or
		an exempt stay."""
		from kamra.pricing import fixed_levy_night, fixed_levy_nights
		prop = frappe.get_cached_doc("Property", self.property)
		one = flt(fixed_levy_night(prop, self.adults, self.billable_children(),
		                           cint(self.get("levy_exempt"))), 2)
		base = one * fixed_levy_nights(prop, nights)
		return base, base * flt(gst) / 100 if self._levy_is_taxed() else 0.0

	def _levy_is_taxed(self) -> bool:
		taxable = frappe.get_cached_doc("Property", self.property).get("room_levy_taxable")
		return bool(cint(taxable if taxable is not None else 1))

	def stay_night_rows(self) -> list:
		"""The night rates inside the stay (day use: its one date). A
		booking priced as a whole keeps the rows of nights it gave up, so they
		come back at the price sold; the booking's screens do not list them."""
		first = getdate(self.check_in_date)
		last = max(getdate(self.check_out_date), getdate(add_days(first, 1)))
		return [r for r in self.get("night_rates") or []
		        if first <= getdate(r.stay_date) < last]

	def held_night_rows(self) -> list:
		"""The night rates the booking's total stands for: those inside the stay
		(stay_night_rows) and, on a booking priced as a whole, one it gave up that
		is already on the bill (whole_price_change)."""
		inside = self.stay_night_rows()
		out = [r for r in self.get("night_rates") or [] if r not in inside]
		if not out or self.is_new():
			return inside
		from kamra.folio import charged_nights
		charged = charged_nights(self.name)
		return inside + [r for r in out if str(getdate(r.stay_date)) in charged]

	def follow_new_dates(self):
		"""Put new dates on a whole-price booking (whole_price_change). A save
		that brings its own total or its own night rows (a channel's modify, an
		amount changed by hand) is left as it is."""
		before = self.get_doc_before_save()
		if not before or before.get("auto_price") \
				or abs(flt(before.amount_after_tax) - flt(self.amount_after_tax)) >= 0.005 \
				or _night_basis(before) != _night_basis(self):
			return
		change = self.whole_price_change(before.check_in_date, before.check_out_date)
		if not change:
			return
		if change["tax"] and not flt(self.amount_before_tax) and not flt(self.tax_amount) \
				and not any(self._night_money(r)[1] for r in self.night_rates):
			# it had no breakdown because it held no tax, and now it gains some
			self.amount_before_tax = flt(self.amount_after_tax)
		self.amount_after_tax = self.whole_price_total(change)
		if flt(self.amount_before_tax) or flt(self.tax_amount):
			# 3 decimals: no currency has more
			self.amount_before_tax = round(flt(self.amount_before_tax) + change["base"], 3)
			self.tax_amount = round(
				flt(self.amount_after_tax) - flt(self.amount_before_tax), 3)
		if flt(self.discount_amount) > 0:
			self.discount_amount = change["discount"]
		for row in self.night_rates:
			row.gst_rate = change["back"].get(str(getdate(row.stay_date)), row.gst_rate)
		for row in change["rows"]:
			self.append("night_rates", row)
		self._sort_night_rates()

	def keep_own_nights(self, sold_in, sold_out, had: list) -> None:
		"""A platform's price for `sold_in`-`sold_out` was just locked on this
		booking and the hotel has it on other dates: a night the hotel added stays
		in the total at the price it had (`had`: the night rows from before), and
		one it took off comes out. Nothing when the hotel keeps a whole price as
		sold (Property.whole_price_follows_dates)."""
		sold, stay = _nights_between(sold_in, sold_out), _nights_between(
			self.check_in_date, self.check_out_date)
		if sold == stay or not cint(frappe.get_cached_value(
				"Property", self.property, "whole_price_follows_dates")):
			return
		was = {str(getdate(r.stay_date)): {
			"stay_date": str(getdate(r.stay_date)), "rate": r.rate, "gst_rate": r.gst_rate,
			"meal_amount": r.meal_amount, "demand_premium_pct": r.demand_premium_pct,
			"hand_price": 0} for r in had}
		gained = [d for d in stay if d not in sold]
		gained_rows = [was[d] for d in gained if d in was] + self._price_added_nights(
			[d for d in gained if d not in was])
		rows = {str(getdate(r.stay_date)): r for r in self.get("night_rates") or []}
		total = flt(self.amount_after_tax)
		for r in gained_rows:
			total += sum(self._night_money(frappe._dict(r)))
		for d in sold:
			if d not in stay and d in rows:
				total -= sum(self._night_money(rows[d]))
		if rows:
			gst = next(iter(rows.values())).gst_rate
			total += sum(self._fixed_levy_money(len(stay), gst)) - sum(self._fixed_levy_money(len(sold), gst))
		from kamra.ledger import home_currency, round_to
		from kamra.pricing import advance_digits
		self.amount_after_tax = round_to(round(total, 6), advance_digits(home_currency(self.property)))
		for r in gained_rows:
			self.append("night_rates", r)
		self._sort_night_rates()

	def _sort_night_rates(self) -> None:
		self.night_rates.sort(key=lambda r: str(r.stay_date))
		for i, row in enumerate(self.night_rates, start=1):
			row.idx = i

	def split_held_nights_again(self):
		"""A booking priced as a whole (an OTA total, an amount typed by the
		desk) keeps its price when the levy exemption changes. With the levy
		inside the rates, each night still to be billed is split again from
		what the guest pays for it, with the levy or without."""
		before = self.get_doc_before_save()
		if (not before or self.get("auto_price") or not self.room_type
				or cint(before.get("levy_exempt")) == cint(self.get("levy_exempt"))
				or any(flt(r.get("hand_price")) > 0 for r in self.get("night_rates") or [])):
			return  # typed nights are priced again by keep_hand_set_nights
		from kamra.pricing import rates_include_levy, room_displayed_rate, room_rate_digits
		if not rates_include_levy(self.property):
			return  # the rates never held the levy: it is billed on top, or not
		from kamra.channel_manager import split_held_night
		from kamra.folio import charged_nights
		digits = room_rate_digits(self.property)
		charged = charged_nights(self.name, digits)
		was = {str(r.stay_date): flt(r.rate) for r in before.get("night_rates") or []}
		rt = frappe.get_doc("Room Type", self.room_type)
		for row in self.get("night_rates") or []:
			night = str(row.stay_date)
			if night in charged or night not in was or abs(was[night] - flt(row.rate)) > 1e-6:
				continue  # on the bill already, or priced again in this save
			if cint(before.get("levy_exempt")):
				paid = flt(row.rate) * (1 + flt(row.gst_rate) / 100)
			else:
				paid = float(room_displayed_rate(
					self.property, flt(row.rate), flt(row.gst_rate), tax_included=True))
			pre, gst = split_held_night(
				self.property, rt, round(paid, 4), self.get("levy_exempt"))
			row.rate, row.gst_rate = round(float(pre), digits), float(gst)

	@staticmethod
	def rate_lock_key_for(inputs: dict) -> str:
		import hashlib
		import json
		raw = json.dumps(inputs, sort_keys=True, default=str)
		return hashlib.sha1(raw.encode()).hexdigest()[:20]  # nosec B324 -- change detector, not security

	def requote(self, check_voucher_limits: bool = False) -> dict:
		"""Price the stay as it stands now, without counting this booking
		in the house's occupancy, with the tax the country pack puts on its
		nights. Used by the save path and the amendment previews, so a preview
		and the save that follows agree."""
		from kamra.localization import pack_for, quote_stay
		from kamra.pricing import quote
		# restrictions are checked in validate_minimum_nights, which knows
		# whether the stay changed and whether it came from a channel
		q = quote(**self.quote_inputs(),
		          check_voucher_limits=check_voucher_limits,
		          # its nights are for selling: a guest in house may leave before
		          check_voucher_nights=self.status != "Checked In",
		          check_restrictions=False,
		          # a platform already sold it: it comes in whatever its price
		          require_price=self.source != "OTA",
		          # and at the price it sold it for, whatever rooms are free now
		          smaller_room_rule=self.source != "OTA",
		          exclude_reservation=None if self.is_new() else self.name)
		return quote_stay(pack_for(self.property), q, self)

	def apply_pricing(self):
		"""Price the booking from the engine while auto_price is on, and lock
		the confirmed nightly rates (`night_rates`).

		Once the stay has its rates, a save that does not change what is
		being sold (dates, room type, party, meal / rate plan, voucher)
		keeps them: later rate, season or demand changes never re-price a
		confirmed booking. Changing what is sold re-quotes and re-locks;
		the desk endpoints (amend_stay, move_reservation) show that price
		and ask for confirmation first. Turn auto_price off to hold manually
		negotiated amounts."""
		if not getattr(self, "auto_price", 0) or not self.room_type:
			return
		inputs = self.quote_inputs()
		key = self.rate_lock_key_for(inputs)
		if (not self.is_new() and self.get("night_rates")
				and self.get("rate_lock_key") == key
				and not self.has_value_changed("auto_price")):
			self._apply_commission()
			return

		q = self.requote(
			# the voucher's dates and use limit apply when it is first
			# attached; a saved booking keeps its discount on later edits
			check_voucher_limits=bool(
				self.is_new() or self.has_value_changed("voucher")),
		)
		self.apply_quote(q, key)

	def apply_quote(self, q: dict, key: str | None):
		"""Put a quote on the booking: its amounts, the immutable snapshot and
		the locked nightly rates, under the lock key of the inputs it priced."""
		self.amount_before_tax = q["amount_before_tax"]
		self.tax_amount = q["tax_amount"]
		# what the guest pays: in the money's decimals, as the folio adds its nights
		self.amount_after_tax = self._money_digits(q["amount_after_tax"])
		# Persist immutable quote snapshot (ADR-008).
		if hasattr(self, "quote_snapshot"):
			import json
			snap = dict(q)
			snap["idempotency_key"] = getattr(self, "idempotency_key", None)
			self.quote_snapshot = json.dumps(snap, default=str)
		# nights already charged keep what the folio holds for them (or
		# get their adjustment lines): the totals follow the same nights
		hold = self.set_night_rates(q)
		if hold["base"] or hold["tax"]:
			self.amount_before_tax, self.tax_amount, self.amount_after_tax = self.held_totals(q, hold)
		self.rate_lock_key = key
		self._apply_commission()

	@staticmethod
	def held_totals(q: dict, hold: dict) -> tuple[float, float, float]:
		"""(before tax, tax, total) of a quote with its held nights
		(hold_charged_nights): what the preview shows and the save keeps."""
		if not hold["base"] and not hold["tax"]:
			return q["amount_before_tax"], q["tax_amount"], q["amount_after_tax"]
		base = round(flt(q["amount_before_tax"]) + hold["base"], 2)
		tax = round(flt(q["tax_amount"]) + hold["tax"], 2)
		return base, tax, round(base + tax, 2)

	def set_night_rates(self, q: dict) -> dict:
		"""Lock the quote's nights on the booking - the rates the folio bills.

		Nights already charged to the folio are held by the property's
		rate-change policy (hold_charged_nights); returns its answer. Lines it decides to post
		wait in flags until on_update."""
		rows = self.quote_night_rows(q)
		self.discount_amount = q["discount"]
		if self.get("price_kept_for") and not self.keeps_moved_price():
			self.price_kept_for = None  # priced again: the kept price is over
		hold = self.hold_charged_nights(
			rows, correct=bool(self.flags.get("correct_charged_nights")), quote=q)
		self.discount_amount = hold["discount"]
		self.flags.rate_change_lines = hold["lines"]
		self.set("night_rates", rows)
		return hold

	def quote_night_rows(self, q: dict) -> list[dict]:
		"""The quote's nights as night-rate rows.

		A rate plan works on the stay total, so each night carries its share
		of the planned total (same spread as folio._rate_plan_factor), and
		the last night absorbs rounding so the nights add up to the quote's
		room total exactly."""
		nightly = q.get("nightly") or []
		plan_free = sum(float(n["rate"]) for n in nightly)
		room_total = float(q.get("room_total") or 0)
		factor = room_total / plan_free if plan_free else 1.0
		meal = 0.0
		if self.meal_plan:
			mp = frappe.db.get_value(
				"Meal Plan", self.meal_plan,
				["price_per_adult", "price_per_child"], as_dict=True) or {}
			from kamra.pricing import meal_night_net
			meal = round(float(meal_night_net(
				self.property, mp, self.adults or 1, self.billable_children())), 6)
		# a price shown with tax / the levy inside it is split by division; the
		# pieces only add back up to the shown price at 6 decimals
		from kamra.pricing import room_rate_digits
		digits = room_rate_digits(self.property)
		rows, running = [], 0.0
		for i, n in enumerate(nightly):
			rate = round(float(n["rate"]) * factor, digits)
			if i == len(nightly) - 1 and plan_free:
				rate = round(room_total - running, digits)
			running += rate
			rows.append({
				"stay_date": n["date"],
				"rate": rate,
				"gst_rate": float(n.get("gst_rate") or 0),
				"meal_amount": meal,
				"demand_premium_pct": float(n.get("demand_premium_pct") or 0),
				# what the desk typed for the night (0: Kamra priced it)
				"hand_price": float(n.get("typed_price") or 0),
			})
		return rows

	def sold_as_key(self) -> str:
		"""What the stay is sold as: everything its room price depends on but
		the dates and meals. Pets and the levy exemption have their own lines,
		so changing them leaves the room price alone."""
		inputs = self.quote_inputs()
		for k in ("check_in_date", "check_out_date", "meal_plan", "night_prices",
		          "pets", "levy_exempt", "levy_free_children"):
			inputs.pop(k, None)
		return self.rate_lock_key_for(inputs)

	def keeps_moved_price(self) -> bool:
		"""Moved to this room with "Keep current price" (api.move_reservation),
		and nothing the room price depends on changed but the dates or meals: a new
		party, rate plan, extra bed or agreed rate is priced as always. As on an
		early arrival, a stay priced as a whole (a voucher, an Amount or Absolute
		rate plan, a holiday package) is re-quoted too."""
		if not self.get("price_kept_for") or self.voucher \
				or self.price_kept_for != self.sold_as_key():
			return False
		if self.rate_plan and frappe.db.get_value(
				"Rate Plan", self.rate_plan, "modifier_type") not in (None, "", "Percent"):
			return False
		from kamra.pricing import active_holiday_package
		return not active_holiday_package(
			self.property, self.check_in_date, self.check_out_date, self.room_type)

	def hold_charged_nights(self, rows: list[dict], correct: bool = False,
	                        quote: dict | None = None) -> dict:
		"""Apply the property's rate-change policy to the nights already
		charged (kamra.settings charged_night_rate_change). Nobody changes
		the rate of a night on the folio in place:

		- Keep charged nights (default): the night keeps what the folio
		  holds; only nights still to come take the new rate.
		- Credit the difference: a lower new rate is credited per night
		  (one Rate Adjustment line, taxed like the night); a higher one is
		  kept, as with Keep.
		- Correct back-dated rates: as Keep, except inside the dedicated
		  correction (correct=True), which reverses each changed night and
		  posts it again at the new rate.

		Mutates `rows` so each charged night carries what the folio will
		hold for it. Returns {base, tax} - the change against the quote's
		totals - plus `lines` to post and `nights` for a preview.

		`quote` is the one the rows come from. `discount` in the answer is what
		its voucher takes off the nights as they are left: the same percentage
		of their price, or the same fixed amount."""
		discount = flt((quote or {}).get("discount"))
		out = {"base": 0.0, "tax": 0.0, "lines": [], "nights": [],
		       "policy": None, "discount": discount}
		if self.is_new() or not rows:
			return out
		from kamra.folio import charged_nights
		from kamra.pricing import room_rate_digits
		digits = room_rate_digits(self.property)
		charged = charged_nights(self.name, digits)
		# an early arrival (api.check_in) keeps the nights the stay was booked
		# for at their booked rate; only the added nights take the new quote
		booked = {}
		if self.flags.get("keep_booked_nights"):
			for r in self.get("night_rates") or []:  # still the booked rows here
				if str(r.stay_date) not in charged:
					booked[str(r.stay_date)] = r
		# the desk re-priced some nights of a saved stay (api.set_stay_prices): the
		# open nights it left alone keep the rate they were booked at instead of
		# taking today's rate card
		held = self.flags.get("hold_nights") or ()
		for r in self.get("night_rates") or []:
			if str(r.stay_date) in held and str(r.stay_date) not in charged:
				booked[str(r.stay_date)] = r
		# after a room move that kept the price, the nights already booked keep it
		# through later changes; a price typed for a night still wins
		if self.keeps_moved_price():
			for r in self.get("night_rates") or []:
				if str(r.stay_date) not in charged and flt(r.get("hand_price")) <= 0:
					booked[str(r.stay_date)] = r
		if not charged and not booked:
			return out
		from kamra.settings import get_setting
		policy = get_setting(self.property, "charged_night_rate_change")
		out["policy"] = policy
		prop = frappe.get_cached_doc("Property", self.property)
		from kamra.folio import _fnb_gst, voucher_on_new_nights
		from kamra.pricing import fixed_levy_night, levy_is_percent
		# the levy the quote charges for a night; an exempt stay is quoted none
		percent = levy_is_percent(prop)
		exempt = cint(self.get("levy_exempt"))
		levy_pct = flt(prop.get("room_levy_percent")) / 100 if percent and not exempt else 0
		# a fixed levy (city tax per person / night) does not follow the rate,
		# only the party and the number of nights the city taxes
		fixed, cap = 0.0, cint(prop.get("room_levy_max_nights"))
		if not percent and any(flt(r["rate"]) for r in rows):
			party = self.quote_inputs()
			fixed = float(fixed_levy_night(
				prop, party["adults"], party["children"], exempt, self.room_type,
				party.get("levy_free_children", 0)))

		def quoted_levy(night, rate):
			if percent:
				return rate * levy_pct
			return 0.0 if cap and date_diff(night, self.check_in_date) >= cap else fixed

		# a voucher takes its share off the room, its % levy and the meals of every
		# night, so one held at another price changes what it takes off
		quoted = [(flt(r["rate"]), flt(r["gst_rate"])) for r in rows]
		meals = sum(flt(r["meal_amount"]) for r in rows) if self.meal_plan else 0.0
		d_levy = d_levy_tax = 0.0
		levy_taxed = cint(prop.get("room_levy_taxable")
		                  if prop.get("room_levy_taxable") is not None else 1)
		# the reversal is the exact charged rate; the replacement and the
		# credit have to use the same decimals or the difference comes back
		money = f",.{digits}f"
		for row in rows:
			night = str(row["stay_date"])
			c = charged.get(night)
			b = booked.get(night)
			if b:
				# a booked night is held like a kept charged night, with no folio
				bb, bg = flt(b.rate), flt(b.gst_rate)
				held_levy = quoted_levy(night, bb)
				c = {"base": bb, "gst_rate": bg, "levy_base": held_levy,
				     "levy_tax": held_levy * bg / 100 if levy_taxed else 0}
				row["demand_premium_pct"] = flt(b.demand_premium_pct)
			if not c:
				continue
			new, new_gst = flt(row["rate"]), flt(row["gst_rate"])
			base, gst = c["base"], c["gst_rate"]
			changed = abs(new - base) >= 0.01 or (correct and abs(new_gst - gst) >= 0.01)
			action = "kept" if changed else "same"
			if b:
				pass  # never corrected or credited: nothing of it is on a folio
			elif changed and correct:
				out["lines"] += [
					{"night": night, "folio": c["folio"], "amount": -base,
					 "gst_rate": gst,
					 "description": f"Rate correction: night of {night} reversed at {base:{money}}"},
					{"night": night, "folio": c["folio"], "amount": round(new, digits),
					 "gst_rate": new_gst,
					 "description": f"Rate correction: night of {night} at {new:{money}}"},
				]
				base, gst, action = new, new_gst, "corrected"
			elif changed and policy == "Credit the difference" and new < base:
				out["lines"].append(
					{"night": night, "folio": c["folio"],
					 "amount": round(new - base, digits), "gst_rate": gst,
					 "description": f"Rate change: night of {night} {base:{money}} to {new:{money}}"})
				action = "credited"
				base = new
			# the folio's levy for the night stays as posted
			# ponytail: the quote taxes its levy at the stay's average rate;
			# a per-night levy rate here can differ by a rounding paisa
			levy_new = quoted_levy(night, new)
			levy_tax_new = levy_new * new_gst / 100 if levy_taxed else 0
			d_levy += c["levy_base"] - levy_new
			d_levy_tax += c["levy_tax"] - levy_tax_new
			if action != "same" and not b:  # the summary is of nights on the folio
				out["nights"].append({"date": night, "charged": c["base"],
				                      "new": round(new, digits), "action": action})
			row["rate"], row["gst_rate"] = round(base, digits), gst

		def nights_money(nights, off):
			"""(before tax, tax, the share left) of the room and meals less `off`."""
			sold = sum(rate for rate, _gst in nights) + meals
			left = 1 - min(1.0, off / sold) if sold else 1.0
			iva = sum(rate * gst for rate, gst in nights) + (meals * flt(_fnb_gst(self.property)) if meals else 0)
			return sold * left, iva / 100 * left, left

		held = [(flt(r["rate"]), flt(r["gst_rate"])) for r in rows]
		was_sold, now_sold = (sum(rate for rate, _gst in n) + meals for n in (quoted, held))
		off = discount
		if off > 0 and was_sold:
			off = off / was_sold * now_sold if voucher_on_new_nights(self) else min(off, now_sold)
			off = out["discount"] = self._money_digits(off)
		was_base, was_tax, was_left = nights_money(quoted, discount)
		base, tax, left = nights_money(held, off)
		if percent and left != was_left:
			# the levy the quote charged was net of its own share
			whole = sum(quoted_levy(str(r["stay_date"]), rate) for r, (rate, _g) in zip(rows, quoted, strict=True))
			whole_tax = sum(quoted_levy(str(r["stay_date"]), rate) * gst / 100
			                for r, (rate, gst) in zip(rows, quoted, strict=True)) if levy_taxed else 0.0
			out["base"] += whole * (left - was_left)
			out["tax"] += whole_tax * (left - was_left)
		part = left if percent else 1.0  # a fixed levy is not discounted
		cents = flt((quote or {}).get("tax_amount"))
		if quote and abs(cents - round(cents, 2)) < 1e-9:
			# a quote whose tax is already whole cents: the nights' tax is rounded
			# once, not twice, or the total could miss the bill by one
			from kamra.ledger import round_to
			was_tax, tax = round_to(round(was_tax, 6), 2), round_to(round(tax, 6), 2)
		out["base"] = round(out["base"] + base - was_base + d_levy * part, 6 if discount > 0 else 2)
		out["tax"] = round(out["tax"] + tax - was_tax + d_levy_tax * part, 2)
		return out

	def _apply_commission(self):
		if getattr(self, "travel_agent", None):
			pct = frappe.db.get_value(
				"Travel Agent", self.travel_agent, "commission_pct") or 0
			self.commission_amount = float(self.amount_before_tax or 0) * float(pct) / 100
		# ponytail: an OTA booking's commission is set once at booking
		# (channel_manager.set_ota_commission) and kept; a re-price does not
		# rescale it. Store the % on the stay if that ever matters.
		elif not self.get("channel"):
			self.commission_amount = 0

	def validate_room_belongs_to_type(self):
		if not self.room:
			return
		room_type = frappe.db.get_value("Room", self.room, "room_type")
		if room_type != self.room_type:
			# help the user by naming the rooms they CAN move to: rooms of the
			# reservation's own type that are free for these dates
			from kamra.api import _available_rooms_raw
			from kamra.notifications import room_no, room_type_name
			free = [
				r.room_number for r in _available_rooms_raw(
					self.property, self.room_type,
					self.check_in_date, self.check_out_date)
				if r.name != self.room
			]
			if free:
				hint = " " + _("Free {0} rooms for these dates: {1}.").format(
					room_type_name(self.room_type), ", ".join(free))
			else:
				hint = " " + _("No {0} rooms are free for these dates.").format(
					room_type_name(self.room_type))
			frappe.throw(
				_("Room {0} belongs to {1}, not {2}.").format(
					room_no(self.room), room_type_name(room_type), room_type_name(self.room_type)
				) + hint
			)

	def validate_no_overlap(self, lock: bool = True):
		"""A physical room can hold only one live reservation per night.

		This check is the seed of Kamra's no-overbooking guarantee: it runs
		on every insert/update, regardless of whether a human or an AI agent
		created the booking. `lock` off: a preview, which only looks
		(api.amend_stay_preview); the save that follows checks it again.
		"""
		if not self.room or self.status in (
			"Cancelled", "No Show", "Checked Out", "Waitlist",
			"Inquiry", "Quoted", "Requested",
		):
			return
		if self.flags.kamra_oversell:
			return  # a guest in house keeps the room (channel_manager._apply_change)
		# serialize concurrent bookings for the same room: the row lock
		# makes the second transaction wait, and the locking read below
		# then sees the first one's committed reservation — check-then-
		# insert alone would let two simultaneous requests both pass
		number = frappe.db.get_value("Room", self.room, "room_number", for_update=lock) or self.room
		# a day-use stay occupies [check_in, check_in + 1 day) — GREATEST
		# normalises both sides of the comparison
		conflict = frappe.db.sql(
			"""
			SELECT name FROM `tabReservation`
			WHERE room = %(room)s
			  AND name != %(name)s
			  AND status IN ('Confirmed', 'Checked In', 'Held', 'Pending Payment')
			  AND check_in_date < GREATEST(%(check_out)s,
			                               DATE_ADD(%(check_in)s, INTERVAL 1 DAY))
			  AND GREATEST(check_out_date,
			               DATE_ADD(check_in_date, INTERVAL 1 DAY)) > %(check_in)s
			LIMIT 1
			""" + ("FOR UPDATE" if lock else ""),
			{
				"room": self.room,
				"name": self.name or "new",
				"check_in": self.check_in_date,
				"check_out": self.check_out_date,
			},
		)
		if conflict:
			frappe.throw(
				_("Room {0} is already booked ({1}) for these dates.").format(
					number, conflict[0][0]
				),
				title=_("Double booking blocked"),
				exc=InventoryRefused,
			)
		self.validate_room_not_blocked()

	def blocked_by(self) -> dict | None:
		"""The active Room Block (repairs, an owner's hold) on this room for a
		night this save newly takes in it. The nights it already had are its own:
		a stay over an old block can still be edited, cut short and checked out."""
		if not self.room:
			return None
		old = None if self.is_new() else self.get_doc_before_save()
		last = max(getdate(self.check_out_date), getdate(add_days(self.check_in_date, 1)))
		held = set()
		from kamra.reservation_state import holds_inventory
		if old and old.room == self.room and holds_inventory(old.status):
			held = set(_nights_between(old.check_in_date, max(
				getdate(old.check_out_date), getdate(add_days(old.check_in_date, 1)))))
		nights = [d for d in _nights_between(self.check_in_date, last) if d not in held]
		for block in frappe.get_all("Room Block", filters={
				"room": self.room, "block_status": "Active",
				"from_date": ("<", str(last)), "to_date": (">", str(self.check_in_date))},
				fields=["name", "from_date", "to_date"], order_by="from_date asc") if nights else ():
			if any(str(block.from_date) <= d < str(block.to_date) for d in nights):
				return block
		return None

	def validate_room_not_blocked(self):
		"""A room held by a Room Block takes no new night: not by extending over
		it, moving into it or handing it out at check-in."""
		if self.flags.kamra_over_block:
			return  # a guest in house keeps the room (channel_manager._apply_change)
		block = self.blocked_by()
		if block:
			frappe.throw(
				_("Room {0} is blocked from {1} to {2}. Choose another room, or release the block first.").format(
					frappe.db.get_value("Room", self.room, "room_number") or self.room,
					formatdate(block.from_date, "dd/MM/yyyy"), formatdate(block.to_date, "dd/MM/yyyy")),
				title=_("Room blocked"),
				exc=InventoryRefused,
			)

	def validate_itinerary_leg(self):
		"""A leg of an itinerary can't overlap another live leg of the same
		trip - the guest can't sleep in two hotels on one night. Runs on
		every save, so amend_stay on one leg is held to it too.

		The link itself is kamra.crs's alone (it sets it with db.set_value
		when it books a leg): a save that adds, moves or drops it, from
		/api/resource say, is refused."""
		previous = None if self.is_new() else self.get_doc_before_save()
		if (self.get("itinerary") or None) != ((previous and previous.get("itinerary")) or None):
			frappe.throw(_("A stay joins or leaves a trip only through the "
			               "trip itself."), frappe.PermissionError)
		from kamra.reservation_state import holds_inventory
		if self.get("itinerary") and holds_inventory(self.status):
			from kamra.crs import assert_leg_fits
			assert_leg_fits(self.itinerary, self.check_in_date,
			                self.check_out_date, self.name, self.property)

	def validate_room_vacant(self):
		"""One guest in a room at a time. The night-based overlap guard lets a
		new stay start on another stay's departure date - right for bookings,
		since the departing guest will be gone by then - but a guest still
		Checked In has not gone. Checking in (or moving in-house) to a room
		whose occupant has not checked out yet is refused until they do."""
		if self.status != "Checked In" or not self.room:
			return
		before = self.get_doc_before_save()
		if before and before.status == "Checked In" and before.room == self.room:
			return  # already in this room; an unrelated edit
		# the occupant holds the room until they check out: their stay runs
		# to their departure date or, while they are still in, to tomorrow
		occupant = frappe.db.sql(
			"""
			SELECT name, guest_name FROM `tabReservation`
			WHERE room = %(room)s AND name != %(name)s
			  AND status = 'Checked In'
			  AND check_in_date < GREATEST(%(check_out)s,
			                               DATE_ADD(%(check_in)s, INTERVAL 1 DAY))
			  AND GREATEST(check_out_date,
			               DATE_ADD(check_in_date, INTERVAL 1 DAY),
			               DATE_ADD(%(today)s, INTERVAL 1 DAY)) > %(check_in)s
			LIMIT 1
			FOR UPDATE
			""",
			{"room": self.room, "name": self.name or "new",
			 "check_in": self.check_in_date, "check_out": self.check_out_date,
			 "today": today()},
			as_dict=True,
		)
		if occupant:
			room_no = frappe.db.get_value("Room", self.room, "room_number") \
				or self.room
			frappe.throw(
				_("Room {0} is still occupied by {1} ({2}). Check them out "
				  "first, or choose another room.").format(
					room_no, occupant[0].guest_name or occupant[0].name,
					occupant[0].name),
				title=_("Room still occupied"),
				exc=InventoryRefused,
			)

	def validate_villa_lockout(self):
		if self.status in (
			"Cancelled", "No Show", "Checked Out", "Waitlist",
			"Inquiry", "Quoted", "Requested",
		) or not self.room_type or self.flags.kamra_oversell:
			return

		conflict = villa_lockout_conflict(
			self.property, self.room_type, self.check_in_date,
			self.check_out_date, exclude=self.name, for_update=True)
		if not conflict:
			return
		if is_entire_place(self.room_type):
			frappe.throw(
				_("This property cannot be booked as an Entire Villa for these dates because an individual room is already booked at {0} under Reservation {1}.").format(
					self.property, conflict
				),
				title=_("Double Booking Blocked"),
				exc=InventoryRefused,
			)
		frappe.throw(
			_("This room cannot be booked for these dates because the Entire Villa is already booked at {0} under Reservation {1}.").format(
				self.property, conflict
			),
			title=_("Double Booking Blocked"),
			exc=InventoryRefused,
		)

	def _check_out_only_through_check_out(self):
		"""A stay becomes Checked Out only through kamra.api.check_out, which
		refuses while the bill is unpaid or laundry / a restaurant bill is
		still open. A status edit (Desk form, REST) would skip all of it."""
		previous = self.get_doc_before_save()
		if (previous and previous.status != "Checked Out"
				and self.status == "Checked Out" and not self.flags.kamra_check_out):
			frappe.throw(_("Use Check out to check a guest out: it makes sure every "
			               "bill is cleared first."), title=_("Check out"))

	def on_update(self):
		lines = self.flags.pop("rate_change_lines", None)
		if lines:
			from kamra.folio import post_rate_lines
			post_rate_lines(self, lines)
		previous = self.get_doc_before_save()
		# the nights already billed follow the voucher; a stay that is over, only
		# when its nights were corrected
		if previous and (lines or self.status != "Checked Out") \
				and (flt(previous.discount_amount) or flt(self.discount_amount)):
			from kamra.folio import sync_voucher
			sync_voucher(self)
		# the bills already saved are worked out on the new total (the half cent
		# of a stay priced with cents follows it: folio._booked_rounding)
		if previous and flt(previous.amount_after_tax) != flt(self.amount_after_tax):
			from kamra.folio import restate_stay_folios
			restate_stay_folios(self.name)
			from kamra.over_paid import on_reservation_saved
			on_reservation_saved(self, previous)
		if previous and (previous.ota_collect or "") != (self.ota_collect or ""):
			from kamra.channel_payments import collector_changed
			collector_changed(self, previous)
		old_status = previous.status if previous else None
		if self.status == old_status:
			# what the hotel charges apart for more guests than the platform sold does not follow the stay by itself
			if self.source == "OTA" and self.status in ("Confirmed", "Checked In") \
					and not self.flags.get("kamra_party_charge_looked_at") and (
					previous.room_type != self.room_type or getdate(previous.check_in_date) != getdate(self.check_in_date)
					or getdate(previous.check_out_date) != getdate(self.check_out_date)):
				from kamra.party_change import tell_to_check
				tell_to_check(self)
			return
		if self.status == "Checked In" and old_status == "Checked Out":
			self.handle_reinstate()
		elif self.status == "Checked In":
			self.handle_check_in()
		elif self.status == "Checked Out":
			self.handle_check_out()
		elif self.status == "Confirmed" and old_status in (
			"Held", "Pending Payment", "Requested", "Waitlist",
		):
			self._notify_confirmed()
		elif self.status == "Cancelled" and old_status != "Checked In":
			# the nights a guest in house slept stay on their bill
			from kamra.folio import void_stay_lines
			void_stay_lines(self.name, "Booking cancelled")

	def _notify_confirmed(self):
		from kamra import whatsapp
		if whatsapp.has_connection(self.property):
			frappe.enqueue(
				"kamra.whatsapp.notify_booking_confirmed",
				reservation=self.name, queue="short",
				enqueue_after_commit=True,
			)
	def _occupied_rooms(self, checking_in=True) -> list[str]:
		"""The rooms this stay holds: its assigned room, or for a whole-villa
		booking whose villa type has no rooms of its own, the member rooms
		(Out of Order ones excluded)."""
		if self.room:
			return [self.room]
		if uses_member_rooms(self.property, self.room_type):
			return [r.name for r in entire_place_rooms(
				self.property, self.room_type,
				include_out_of_order=not checking_in)]
		if checking_in:
			frappe.throw(_("Assign a room before check-in."))
		return []

	def handle_check_in(self):
		rooms = self._occupied_rooms()
		at = now_datetime()
		self.db_set({"actual_check_in": at, "checked_in_at": at,
		             "checked_in_by": frappe.session.user},
		            update_modified=False)
		# everyone on the register so far arrived with the guest; someone
		# added later gets their own time (api.update_occupants)
		for occ in self.get("occupants") or []:
			if not occ.get("arrived_at"):
				occ.db_set("arrived_at", at, update_modified=False)
		for room in rooms:
			frappe.db.set_value("Room", room, "occupancy_status", "Occupied")
		from kamra.folio import open_folio

		open_folio(self)
		# the advance stops being a deposit the moment the guest is in house:
		# it pays the stay, so it moves to the Guest ledger
		from kamra.ledger import transfer_advances_to_guest
		transfer_advances_to_guest(self.name)
		self.log_action("check_in", minutes_saved=10)

	def handle_reinstate(self):
		"""Back in house after a checkout undone the same day: the rooms are
		occupied again and the checkout clean is one for the guest in it. The folios stay as they are (kamra.api.reinstate_checkout
		reopened them)."""
		self.db_set({"actual_check_out": None, "check_out_business_date": None},
		            update_modified=False)
		from kamra.housekeeping import set_room_status
		for room in self._occupied_rooms(checking_in=False):
			if frappe.db.get_value("Room", room, "housekeeping_status") == "Dirty":
				# it stays Dirty (the guest used it) for the next service
				set_room_status(room, "Dirty", occupancy="Occupied")
			else:
				frappe.db.set_value("Room", room, "occupancy_status", "Occupied")
		for task in frappe.get_all("Housekeeping Task", pluck="name", filters={
				"reservation": self.name, "task_type": "Checkout Clean",
				"status": ("in", ["Pending", "In Progress"])}):
			frappe.delete_doc("Housekeeping Task", task, ignore_permissions=True)

	def handle_check_out(self):
		from kamra.business_date import get_business_date
		self.db_set({"actual_check_out": now_datetime(),
		             "check_out_business_date": get_business_date(self.property)},
		            update_modified=False)
		from kamra.folio import post_remaining_nights
		from kamra.ledger import transfer_advances_to_guest

		post_remaining_nights(self)
		# a no-op unless an advance reached the stay some other way
		transfer_advances_to_guest(self.name)
		from kamra.housekeeping import set_room_status
		from kamra.lost_race import LOST
		for room in self._occupied_rooms(checking_in=False):
			hk, occ = frappe.db.get_value(
				"Room", room, ["housekeeping_status", "occupancy_status"]) or (None, None)
			if hk == "Out of Order":
				# out of service: never flipped to Dirty, no checkout clean.
				# Only one that went out of order mid-stay is freed.
				if occ == "Occupied":
					frappe.db.set_value("Room", room, "occupancy_status", "Vacant")
				continue
			frappe.db.savepoint("room_clean")
			try:
				set_room_status(room, "Dirty", occupancy="Vacant", job={"reservation": self.name})
			except LOST:
				raise  # the whole check-out is made again (kamra.lost_race)
			except Exception:
				# the guest leaves whatever happens to the clean
				frappe.db.rollback(save_point="room_clean")
				frappe.clear_last_message()
				from kamra.privacy import guest_traceback
				frappe.log_error(title=f"Check-out {self.name}: the clean of {room} was not written"[:140], message=guest_traceback(self))
				frappe.db.set_value("Room", room, {"occupancy_status": "Vacant", "housekeeping_status": "Dirty"})
		self.log_action("check_out", minutes_saved=12)

	def log_action(self, action_type, minutes_saved=0):
		from kamra.savings import log_action

		log_action(
			action_type=action_type,
			reference_doctype="Reservation",
			reference_name=self.name,
			property=self.property,
			minutes_saved=minutes_saved if self.source == "AI Agent" else 0,
			rationale=f"Reservation {self.name} moved to {self.status}",
		)


def _closed_stay_rules(rules: dict, nights: int, check_in, check_out) -> list[str]:
	"""What the stay restrictions of these dates refuse, besides the minimum
	stay: stop sell, closed to arrival or departure, the maximum stay. The
	same wording search_stay gives the booking page."""
	from frappe.utils import formatdate
	out = []
	if rules.get("stop_sell"):
		out.append(_("These dates are closed to new bookings."))
	if rules.get("closed_to_arrival"):
		out.append(_("Arrivals are not possible on {0}.").format(formatdate(check_in)))
	if rules.get("closed_to_departure"):
		out.append(_("Departures are not possible on {0}.").format(formatdate(check_out)))
	if rules.get("max_stay") and nights > int(rules["max_stay"]):
		most = int(rules["max_stay"])
		out.append(_("These dates allow a stay of at most 1 night.") if most == 1
		           else _("These dates allow a stay of at most {0} nights.").format(most))
	return out
