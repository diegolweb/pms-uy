"""The guest profile's identity documents: what is on file, whether it is
still valid, and whether it has been used on earlier stays. Warnings only:
nothing here may stop an arrival."""

from __future__ import annotations

from contextlib import contextmanager

import frappe

from kamra import api, checkin
from kamra.guest_documents import EXPIRING_DAYS, guest_documents, id_status, own_profile
from kamra.tests.audit_fixtures import (
	PROP_A,
	TODAY,
	AuditTestCase,
	d,
	make_guest,
	make_property,
	make_reservation,
	make_room,
	make_room_type,
)


class _GuestCase(AuditTestCase):
	properties = (PROP_A,)

	def setUp(self):
		super().setUp()
		self.at(TODAY, "kamra.folio", "kamra.business_date", "kamra.guest_documents")
		make_property(PROP_A, business_date=TODAY)
		self.rt = make_room_type(PROP_A, "STD", base_price=1000)
		self.room = make_room(PROP_A, self.rt, "101")

	def stay(self, guest, **kw):
		return make_reservation(PROP_A, self.rt, d(-30), d(-28), "Checked Out",
		                        guest=guest, **kw)


class SharedProfileTestCase(_GuestCase):
	"""Two rooms under one profile: the sex and the date of birth of one person
	never pass to the other with their document (they go to the guest register)."""

	SEEN = ("gender", "date_of_birth", "nationality", "city", "phone")

	def two_rooms(self, **fields):
		make_room(PROP_A, self.rt, "102")
		guest = make_guest("UT Shared", phone="+59899000111", **{
			"id_type": "Passport", "id_number": "UTA30111099", "nationality": "Argentine", "gender": "Male",
			"date_of_birth": "1971-07-07", "city": "UT City", **fields})
		return guest, [make_reservation(PROP_A, self.rt, d(0), d(2), guest=guest).name for _n in range(2)]

	def seen(self, reservation):
		guest = frappe.db.get_value("Reservation", reservation, "guest")
		row = frappe.db.get_value("Guest", guest, self.SEEN, as_dict=True)
		return guest, [str(row[f]) if row[f] else None for f in self.SEEN]

	def test_another_number_does_not_take_the_sex_nor_the_birth(self):
		shared, (one, two) = self.two_rooms()
		first = self.seen(one)
		checkin.save_guest_details(two, id_type="Passport", id_number="UTA22222222", nationality="Argentine")
		guest, seen = self.seen(two)
		self.assertNotEqual(guest, shared)
		self.assertEqual(seen, [None, None, "Argentine", "UT City", "+59899000111"])
		self.assertEqual(self.seen(one), first)

	def test_another_number_of_another_country_does_not_either(self):
		shared, (_one, two) = self.two_rooms()
		checkin.save_guest_details(two, id_type="Passport", id_number="UTB22222222", nationality="Brazilian")
		guest, seen = self.seen(two)
		self.assertNotEqual(guest, shared)
		self.assertEqual(seen[:3], [None, None, "Brazilian"])

	def test_what_is_written_with_the_number_is_kept_even_if_it_is_the_same(self):
		_shared, (_one, two) = self.two_rooms()
		checkin.save_guest_details(two, id_type="Passport", id_number="UTA22222222", nationality="Argentine",
		                           gender="Male", date_of_birth="1990-02-03")
		self.assertEqual(self.seen(two)[1][:2], ["Male", "1990-02-03"])

	def test_a_profile_that_already_had_the_number_is_not_filled_with_them(self):
		_shared, (_one, two) = self.two_rooms()
		theirs = make_guest("UT Shared", phone="+59899000111", id_type="Passport", id_number="UTA22222222",
		                    nationality="Argentine")
		checkin.save_guest_details(two, id_type="Passport", id_number="UTA22222222", nationality="Argentine")
		guest, seen = self.seen(two)
		self.assertEqual((guest, seen[:2]), (theirs, [None, None]))

	def test_a_number_corrected_on_a_profile_nobody_shares_loses_nothing(self):
		shared, (one, two) = self.two_rooms()
		frappe.db.set_value("Reservation", one, "status", "Cancelled")
		before = self.seen(two)
		checkin.save_guest_details(two, id_type="Passport", id_number="UTA30111098", nationality="Argentine")
		self.assertEqual(self.seen(two), before)
		self.assertEqual(frappe.db.get_value("Guest", shared, "id_number"), "UTA30111098")

	@contextmanager
	def undone(self):
		"""The next case starts without this one's profiles: one of the same name and phone that has the number is taken."""
		frappe.db.savepoint("ut_87b")
		try:
			yield
		finally:
			frappe.db.rollback(save_point="ut_87b")
			frappe.local.document_cache = {}

	def test_a_stay_that_left_keeps_its_document(self):
		"""Its number whole or masked at its check-out, and the same nights or the same group: what is written for the other
		room is that person's, with neither the sex nor the birth of the first. The same number is the same person."""
		for number in ("UTA30111099", "•••••••1099"):
			for typed in ("UTA22222222", "UTA30111098", "UTA30111099"):
				with self.subTest(number=number, typed=typed), self.undone():
					shared, (one, two) = self.two_rooms(id_number=number)
					frappe.db.set_value("Reservation", one, "status", "Checked Out")
					first = self.seen(one)
					self.assertTrue(checkin.checkin_flow(two)["guest"]["shared"])
					checkin.save_guest_details(two, id_type="Passport", id_number=typed, nationality="Argentine")
					self.assertEqual(self.seen(one), first)
					guest, seen = self.seen(two)
					if typed == "UTA30111099":
						self.assertEqual((guest, seen), first)
					else:
						self.assertNotEqual(guest, shared)
						self.assertEqual(seen, [None, None, "Argentine", "UT City", "+59899000111"])
						self.assertEqual(frappe.db.get_value("Guest", shared, "id_number"), number)

	def alone(self, **fields):
		shared, (one, two) = self.two_rooms(**fields)
		frappe.db.set_value("Reservation", one, "status", "Cancelled")
		self.assertFalse(checkin.checkin_flow(two)["guest"]["shared"])
		return shared, two

	def test_another_number_on_a_profile_nobody_shares_asks_the_sex_and_the_birth_again(self):
		"""Who booked may not be who stays. The rest stays on the profile, and what is written with the number is kept."""
		for written, want in (({}, [None, None]), ({"gender": "Male"}, ["Male", None]),
		                      ({"gender": "Male", "date_of_birth": "1971-07-07"}, ["Male", "1971-07-07"])):
			with self.subTest(written=written), self.undone():
				shared, two = self.alone()
				checkin.save_guest_details(two, id_type="Passport", id_number="UTA22222222", nationality="Argentine", **written)
				self.assertEqual(self.seen(two), (shared, [*want, "Argentine", "UT City", "+59899000111"]))
				self.assertEqual(frappe.db.get_value("Guest", shared, "id_number"), "UTA22222222")

	def test_one_character_corrected_is_the_same_person(self):
		"""One changed, dropped, added or swapped with its neighbour, also against a number masked at an earlier check-out;
		two are another number."""
		for number in ("UTA30111099", "•••••••1099"):
			for typed, kept in (("UTA30111098", True), ("UTA3011109", True), ("UTA301110999", True), ("UTA30110199", True),
			                    ("UTA30111088", False), ("UTA30119011", False)):
				with self.subTest(number=number, typed=typed), self.undone():
					shared, two = self.alone(id_number=number)
					checkin.save_guest_details(two, id_type="Passport", id_number=typed, nationality="Argentine")
					self.assertEqual((self.seen(two)[0], self.seen(two)[1][:2]),
					                 (shared, ["Male", "1971-07-07"] if kept else [None, None]))
	
	def test_with_no_number_on_the_shared_profile_they_stay_with_neither(self):
		"""Already there, or the sex written at one room's check-in before its document: whichever room gives its number
		first, nobody has the other's."""
		for first, birth in ((0, None), (1, None), (0, "1971-07-07"), (1, "1971-07-07")):
			with self.subTest(first=first, birth=birth):
				_shared, rooms = self.two_rooms(id_type=None, id_number=None, gender=None, date_of_birth=birth)
				checkin.save_guest_details(rooms[0], gender="Male")
				for n in (first, 1 - first):
					checkin.save_guest_details(rooms[n], id_type="Passport", id_number=f"UTA2222222{n}", nationality="Argentine")
				self.assertEqual([self.seen(r)[1][:4] for r in rooms], [[None, None, "Argentine", "UT City"]] * 2)
				self.assertNotEqual(self.seen(rooms[0])[0], self.seen(rooms[1])[0])
				for r in rooms:
					frappe.db.set_value("Reservation", r, "status", "Cancelled")

	def test_another_type_of_document_without_its_number_does_not_take_them_either(self):
		shared, (one, two) = self.two_rooms()
		own_profile(frappe.get_doc("Reservation", two), {"nationality": "Brazilian", "id_type": "National ID"})
		self.assertNotEqual(self.seen(two)[0], shared)
		self.assertEqual((self.seen(one)[1][:2], self.seen(two)[1][:2]), (["Male", "1971-07-07"], [None, None]))


class GuestDocumentsTestCase(_GuestCase):
	def test_status_none_valid_expiring_expired(self):
		self.assertEqual(id_status(None, False), "none")
		# many IDs never expire: no date is valid, not lapsed
		self.assertEqual(id_status(None, True), "valid")
		self.assertEqual(id_status(d(-1), True), "expired")
		self.assertEqual(id_status(d(0), True), "expiring")
		self.assertEqual(id_status(d(EXPIRING_DAYS), True), "expiring")
		self.assertEqual(id_status(d(EXPIRING_DAYS + 1), True), "valid")

	def test_a_guest_with_no_papers_has_nothing_on_file(self):
		docs = guest_documents(make_guest("UT Bare"))
		self.assertFalse(docs["id"]["on_file"])
		self.assertEqual(docs["id"]["status"], "none")
		self.assertFalse(docs["address_proof"]["on_file"])
		self.assertEqual(docs["used"]["count"], 0)

	def test_typed_id_with_dates_is_on_file_and_expired_is_flagged(self):
		g = make_guest("UT Passport", id_type="Passport", id_number="P243869",
		               id_place_of_issue="Bangalore", id_issue_date=d(-4000),
		               id_expiry_date=d(-3))
		docs = guest_documents(g)
		self.assertTrue(docs["id"]["on_file"])
		self.assertEqual(docs["id"]["place_of_issue"], "Bangalore")
		self.assertEqual(docs["id"]["status"], "expired")

	def test_an_id_cannot_expire_before_it_was_issued(self):
		with self.assertRaisesRegex(frappe.ValidationError, "expire before"):
			make_guest("UT Typo", id_type="Passport", id_number="P1",
			           id_issue_date=d(0), id_expiry_date=d(-10))

	def test_used_on_earlier_stays_counts_scans_held_and_discarded(self):
		g = make_guest("UT Repeat", id_type="Passport", id_number="P777")
		held = self.stay(g)
		frappe.db.set_value("Reservation", held.name, {
			"id_document": "/private/files/x.jpg", "id_document_on": f"{d(-30)} 10:00:00"})
		gone = self.stay(g)
		frappe.db.set_value("Reservation", gone.name, "id_document_discarded", 1)
		self.stay(g)  # never captured
		docs = guest_documents(g)
		self.assertEqual(docs["used"]["count"], 2)
		self.assertEqual(docs["id"]["scan_reservation"], held.name)
		# only a stay that still holds a scan offers one
		frappe.db.set_value("Reservation", held.name, "id_document", None)
		self.assertIsNone(guest_documents(g)["id"]["scan_reservation"])

	def test_guest_journey_carries_the_documents_and_dates(self):
		g = make_guest("UT Journey", id_type="Aadhaar", id_number="XXXX1234",
		               id_expiry_date=d(400))
		self.stay(g)
		out = api.guest_journey(g)
		self.assertEqual(out["guest"]["id_expiry_date"], d(400))
		self.assertEqual(out["documents"]["id"]["status"], "valid")

	def test_check_in_sees_the_id_on_file_and_an_expired_one_does_not_block(self):
		g = make_guest("UT Arrive", id_type="Passport", id_number="P999",
		               id_expiry_date=d(-1))
		res = make_reservation(PROP_A, self.rt, d(0), d(2), "Confirmed", guest=g,
		                       room=self.room, adults=1)
		flow = checkin.checkin_flow(res.name)
		ctx = flow["guest"]
		self.assertTrue(ctx["id_on_file"])
		self.assertEqual(ctx["id_status"], "expired")
		self.assertEqual(ctx["id_expiry_date"], d(-1))
		# a warning for the desk, never a reason to refuse the arrival: the
		# expired ID still counts as an ID that was collected
		self.assertTrue(flow["ids"]["ok"])
		self.assertEqual(flow["ids"]["missing"], [])


def _png() -> str:
	"""A tiny real PNG as a data URL, as the camera or an upload sends it."""
	import base64
	import io

	from PIL import Image

	buf = io.BytesIO()
	Image.new("RGB", (8, 8), (40, 120, 90)).save(buf, format="PNG")
	return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()


class GuestImagesTestCase(_GuestCase):
	"""The optional photo, ID and address images kept on the profile."""

	def files(self, guest, field):
		return frappe.get_all("File", filters={"attached_to_doctype": "Guest", "attached_to_name": guest,
		                                       "attached_to_field": field}, fields=["name", "is_private"])

	def test_photo_is_saved_privately_read_back_replaced_and_removed(self):
		from kamra.guest_documents import guest_file, remove_guest_file, save_guest_file

		g = make_guest("Asha Rao")
		save_guest_file(g, "photo", _png())
		save_guest_file(g, "photo", _png())  # replaces, never piles up
		files = self.files(g, "photo")
		self.assertEqual(len(files), 1)
		self.assertTrue(files[0].is_private)
		self.assertTrue(guest_documents(g)["photo"])
		self.assertTrue(guest_file(g, "photo")["data"].startswith("data:image/"))

		remove_guest_file(g, "photo")
		self.assertEqual(self.files(g, "photo"), [])
		self.assertFalse(guest_documents(g)["photo"])

	def test_a_document_that_reads_as_text_opens(self):
		"""Frappe hands over a file that decodes as UTF-8 as text: opening it was a 500."""
		import base64

		from frappe.utils.file_manager import save_file

		from kamra.api import id_document_image
		from kamra.guest_documents import _field, guest_file

		stored = "Cédula 1.234.567-2".encode()
		g = make_guest("Plain Text")
		res = make_reservation(PROP_A, self.rt, d(1), d(2), guest=g)
		for dt, dn, field, read in (("Guest", g, _field("id"), lambda: guest_file(g, "id")),
		                            ("Reservation", res.name, "id_document", lambda: id_document_image(res.name))):
			f = save_file("id-85c.txt", stored, dt, dn, df=field, is_private=1)
			frappe.db.set_value(dt, dn, field, f.file_url)
			self.assertEqual(base64.b64decode(read()["data"].partition("base64,")[2]), stored)

	def test_verify_and_discard_keeps_no_id_image_but_takes_a_photo(self):
		from kamra.guest_documents import save_guest_file

		frappe.db.set_value("Property", PROP_A, "id_retention", "Verify & Discard")
		g = make_guest("Ravi Menon")
		self.stay(g)
		with self.assertRaises(frappe.ValidationError):
			save_guest_file(g, "id", _png())
		with self.assertRaises(frappe.ValidationError):
			save_guest_file(g, "address", _png())
		save_guest_file(g, "photo", _png())
		self.assertTrue(guest_documents(g)["photo"])

	def test_a_number_masked_at_an_earlier_checkout_is_not_an_id_on_file(self):
		g = make_guest("Back Again", id_type="Passport", id_number="•••••3456")
		res = make_reservation(PROP_A, self.rt, d(0), d(1), room=self.room, guest=g)
		flow = checkin.checkin_flow(res.name)
		self.assertEqual((flow["guest"]["id_on_file"], flow["guest"]["id_status"]), (False, "none"))
		self.assertIn(res.guest_name, flow["ids"]["missing"])
		# the number alone is on file, its photo is not
		frappe.db.set_value("Guest", g, "id_number", "AB123456")
		flow = checkin.checkin_flow(res.name)
		self.assertEqual((flow["guest"]["id_on_file"], flow["guest"]["id_photo_on_file"]), (True, False))
		# Aadhaar is always kept masked: that is the document
		make_property(PROP_A, country="India", business_date=TODAY)
		frappe.db.set_value("Guest", g, {"id_type": "Aadhaar", "id_number": "••••••••1012"})
		self.assertTrue(checkin.checkin_flow(res.name)["guest"]["id_on_file"])

	def test_a_new_id_photo_tells_the_country_pack_of_the_stay_in_house(self):
		from unittest.mock import patch

		from kamra import localization
		from kamra.guest_documents import save_guest_file

		frappe.db.set_value("Property", PROP_A, "id_retention", "Store")
		g = make_guest("Late Photo")
		res = make_reservation(PROP_A, self.rt, d(0), d(1), "Checked In", room=self.room, guest=g)
		self.stay(g)  # an earlier stay is not told
		told = []
		pack = localization.pack_for(PROP_A)
		with patch.object(pack, "guest_document_changed", told.append, create=True):
			save_guest_file(g, "photo", _png())
			self.assertEqual(told, [])
			save_guest_file(g, "id", _png())
			api.upload_id_document(res.name, _png())
			checkin.save_guest_details(res.name, id_type="Passport", id_number="AB123456")
		self.assertEqual(told, [res.name] * 3)

	def test_store_keeps_the_id_image_and_erasure_removes_every_image(self):
		from kamra.guest_documents import save_guest_file
		from kamra.privacy import erase_guest

		frappe.db.set_value("Property", PROP_A, "id_retention", "Store")
		g = make_guest("Meera Iyer")
		self.stay(g)
		save_guest_file(g, "id", _png())
		save_guest_file(g, "photo", _png())
		self.assertTrue(guest_documents(g)["id"]["file"])

		erase_guest(g)
		self.assertEqual(self.files(g, "id_file") + self.files(g, "photo"), [])
		self.assertFalse(frappe.db.get_value("Guest", g, "photo"))

	def test_a_guest_that_does_not_exist_keeps_no_picture(self):
		"""It said "ok" and left the picture attached to nobody."""
		from kamra.guest_documents import save_guest_file

		for kind in ("photo", "id", "visa", "address"):
			with self.assertRaisesRegex(frappe.ValidationError, "Guest not found"):
				save_guest_file("GUEST-NOBODY", kind, _png())
		self.assertFalse(frappe.db.exists("File", {"attached_to_doctype": "Guest", "attached_to_name": "GUEST-NOBODY"}))

	def test_an_unknown_kind_is_refused(self):
		from kamra.guest_documents import save_guest_file

		with self.assertRaises(frappe.ValidationError):
			save_guest_file(make_guest("Test Kind"), "passport_scan", _png())
