"""An admin deletes a guest's document (85D): who may, what goes for good, and what another booking or profile keeps."""

import frappe

from kamra import api, checkin
from kamra.guest_documents import guest_documents, guest_file, remove_guest_file, save_guest_file
from kamra.id_documents import remove_stay_document
from kamra.tests.audit_fixtures import (
	PROP_A,
	AuditTestCase,
	d,
	ensure_user,
	make_guest,
	make_property,
	make_reservation,
	make_room,
	make_room_type,
)

GONE = "it cannot be recovered"


def photo(shade: int = 90) -> str:
	import base64
	import io

	from PIL import Image

	buf = io.BytesIO()
	Image.new("RGB", (24, 16), (shade, 120, 90)).save(buf, format="PNG")
	return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()


class DocumentDeletedTestCase(AuditTestCase):
	def setUp(self):
		super().setUp()
		make_property(PROP_A, id_retention="Store")
		self.rt = make_room_type(PROP_A, "UTDD")
		self.guest, self.other = make_guest("UT Mine", id_number="AB123456"), make_guest("UT Theirs")
		self.res, self.theirs = (make_reservation(PROP_A, self.rt, d(0), d(2), guest=g,
			room=make_room(PROP_A, self.rt, f"UTDD{n}")).name for n, g in enumerate((self.guest, self.other)))

	def person(self, role: str) -> str:
		frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- to make the account
		user = ensure_user(f"ut-dd-{role.lower().replace(' ', '-')}@example.com", [role])
		self.addCleanup(frappe.set_user, "Administrator")
		frappe.set_user(user)  # nosemgrep: frappe-setuser -- the role under test
		return user

	def files(self, doctype, name):
		return frappe.get_all("File", {"attached_to_doctype": doctype, "attached_to_name": name},
			["name", "file_name", "file_url", "attached_to_field"])

	def on_disk(self, url: str) -> bool:
		import os
		return os.path.exists(frappe.get_site_path(url.lstrip("/")))

	def committed(self):
		"""What the end of a request does with the files (File._delete_file_on_disk runs after the commit)."""
		frappe.db.after_commit.run()

	def refused(self, fn, *args):
		with self.assertRaises(frappe.PermissionError):
			fn(*args)
		frappe.clear_messages()

	def test_the_picture_another_booking_also_has_stays_and_opens(self):
		"""The desk had put the ID of the guest of one booking on another: one file, two File rows."""
		api.upload_id_document(self.theirs, photo())
		api.upload_id_document(self.res, photo())
		save_guest_file(self.other, "id", frappe.call(api.id_document_image, reservation=self.theirs)["data"])
		url = frappe.db.get_value("Reservation", self.res, "id_document")
		self.assertEqual(url, frappe.db.get_value("Reservation", self.theirs, "id_document"))
		before = api.id_document_image(self.theirs)["data"], guest_file(self.other, "id")["data"]
		self.addCleanup(lambda: [frappe.get_doc("File", f.name).delete_file_from_filesystem()
			for f in self.files("Reservation", self.theirs)])

		self.person("Hotel Admin")
		remove_stay_document(self.res)
		self.committed()
		self.assertTrue(self.on_disk(url))
		self.assertEqual((api.id_document_image(self.theirs)["data"], guest_file(self.other, "id")["data"]), before)
		self.assertEqual(self.files("Reservation", self.res), [])
		self.assertEqual(frappe.db.get_value("Reservation", self.res, ["id_document", "id_document_discarded"]), (None, 0))
		remove_stay_document(self.theirs)
		remove_guest_file(self.other, "id")
		self.committed()
		self.assertFalse(self.on_disk(url))  # nobody has it any more

	def test_only_the_admin(self):
		row = api.update_occupants(self.res, [{"full_name": "UT Third", "age": 40}])["rows"][0]["row"]
		api.upload_id_document(self.res, photo())
		api.upload_occupant_id(self.res, row, photo(10))
		for kind in ("id", "visa", "address", "photo"):
			save_guest_file(self.guest, kind, photo(30))
		had = len(self.files("Reservation", self.res)), len(self.files("Guest", self.guest))
		self.assertEqual(had, (2, 4))
		for role in ("Front Desk", "Housekeeping", "Housekeeping Supervisor", "Finance", "Revenue Manager", "Kamra Agent"):
			with self.subTest(role):
				self.person(role)
				self.refused(remove_stay_document, self.res)
				self.refused(remove_stay_document, self.res, row)
				for kind in ("id", "visa", "address"):
					self.refused(remove_guest_file, self.guest, kind)
				self.assertEqual((len(self.files("Reservation", self.res)), len(self.files("Guest", self.guest))), had)
		self.person("Front Desk")
		api.upload_id_document(self.res, photo(60))  # another one over it, as always
		remove_guest_file(self.guest, "photo")  # not a document
		self.person("Hotel Admin")
		remove_stay_document(self.res)
		remove_stay_document(self.res, row)
		for kind in ("id", "visa", "address"):
			remove_guest_file(self.guest, kind)
		self.assertEqual(self.files("Reservation", self.res) + self.files("Guest", self.guest), [])
		self.assertEqual(api.reservation_detail(self.res)["documents"], [])

	def test_nor_does_the_desk_delete_through_frappe_what_it_uploaded(self):
		"""The desk owns the File of what it scans, and Frappe lets an owner delete it, or take it off its record first."""
		from frappe.api import v1
		from frappe.desk.form.utils import remove_attach

		def form(**data):
			frappe.local.form_dict = frappe._dict(data)
		self.addCleanup(setattr, frappe.local, "form_dict", frappe.local.form_dict)

		def put(name, **data):
			form(data=frappe.as_json(data))
			v1.update_doc("File", name)

		def detach(name):
			form(fid=name)
			remove_attach()
		self.person("Front Desk")
		row = api.update_occupants(self.res, [{"full_name": "UT Third", "age": 40}])["rows"][0]["row"]
		api.upload_id_document(self.res, photo())
		third = api.upload_occupant_id(self.res, row, photo(10))["file"]
		for shade, kind in enumerate(("id", "visa", "address", "photo")):
			save_guest_file(self.guest, kind, photo(30 + 9 * shade))
		mine = [f for f in self.files("Reservation", self.res) + self.files("Guest", self.guest) if f.attached_to_field != "photo"]
		self.assertEqual(len(mine), 5)

		def opens():
			return [api.id_document_image(self.res)["data"], *(guest_file(self.guest, k)["data"] for k in ("id", "visa", "address"))]
		before = opens()
		frappe.db.set_value("Stay Occupant", row, "id_file", None)  # the row lost it: still their document
		for f in mine:
			self.assertEqual(frappe.db.get_value("File", f.name, "owner"), frappe.session.user)
			with self.subTest(f.file_name):
				self.refused(frappe.client.delete, "File", f.name)
				self.refused(v1.delete_doc, "File", f.name)
				self.refused(detach, f.name)
				for change in ({"attached_to_doctype": None, "attached_to_name": None}, {"attached_to_name": self.theirs,
						"attached_to_doctype": "Reservation"}, {"attached_to_field": "photo"}, {"file_name": "x.png"}, {"is_private": 0},
						{"file_url": "/private/files/x.png"}):
					self.refused(lambda: put(f.name, **change))
				own = frappe.get_doc({"doctype": "File", "file_name": "x.png", "file_url": f.file_url, "is_private": 1}).insert()
				self.assertEqual(own.file_url, f.file_url)
				self.refused(lambda: put(own.name, is_private=0))
				put(own.name, content_hash="ut")
				frappe.client.delete("File", own.name)
				self.committed()
				self.assertTrue(self.on_disk(f.file_url))
				# nor with a file of their own that says it is at that address, is its thumbnail or has its content
				mark = frappe.db.get_value("File", f.name, "content_hash")
				for says in ({"file_url": f.file_url.replace("/files/", "/files//")}, {"thumbnail_url": f.file_url},
						{"thumbnail_url": f"/x/{f.file_url.split('/')[-1]}/"}, {"content_hash": mark}):
					own = frappe.get_doc({"doctype": "File", "file_name": "ut-own.txt", "is_private": 1, "content": "UT own"}).insert()
					put(own.name, **says)
					if "content_hash" in says:
						self.refused(lambda: put(own.name, is_private=0))
					put(own.name, content_hash="ut")
					frappe.client.delete("File", own.name)
					self.committed()
					self.assertTrue(self.on_disk(f.file_url), says)
		self.assertEqual(opens(), before)
		self.assertTrue(self.on_disk(third))
		frappe.db.set_value("Stay Occupant", row, "id_file", third)
		# what is not a document, as always
		paper = frappe.get_doc({"doctype": "File", "file_name": "ut-voucher.txt", "is_private": 1, "content": "UT",
			"attached_to_doctype": "Reservation", "attached_to_name": self.res}).insert(ignore_permissions=True).name
		face = next(f.name for f in self.files("Guest", self.guest) if f.attached_to_field == "photo")
		for name in (paper, face):
			frappe.client.delete("File", name)
			self.assertFalse(frappe.db.exists("File", name))
		api.upload_id_document(self.res, photo(200))
		save_guest_file(self.guest, "visa", photo(210))  # and another one over it
		self.assertEqual([len([f for f in self.files(*r) if f.attached_to_field == k]) for r, k in (
			(("Reservation", self.res), "id_document"), (("Guest", self.guest), "visa_file"))], [1, 1])
		self.person("Hotel Admin")
		for scan in self.files("Reservation", self.res):
			frappe.client.delete("File", scan.name)
			self.committed()
			self.assertFalse(self.on_disk(scan.file_url))
		frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- who erases a guest's data
		from kamra.privacy import erase_guest
		erase_guest(self.guest)
		self.assertEqual(self.files("Guest", self.guest), [])

	def test_erasing_a_guest_clears_the_companions_from_the_history_of_the_stay(self):
		from frappe.core.doctype.version.version import get_diff

		from kamra.privacy import erase_guest
		mine = make_guest("José Muñoz")
		frappe.db.set_value("Reservation", self.res, "guest", mine)
		stay = lambda: frappe.get_doc("Reservation", self.res)  # noqa: E731
		steps = [stay()]
		for rows in ([{"full_name": "Zoë Companion", "age": 40, "id_type": "Passport", "id_number": "ZC998877"}],
		             [{"full_name": "Zoë Renamed", "age": 40, "id_type": "Passport", "id_number": "ZC998866", "phone": "+59899112233"}], []):
			held = [r.name for r in stay().occupants]
			api.update_occupants(self.res, [{**r, **({"row": held[0]} if held else {})} for r in rows])
			steps.append(stay())
		steps[1].occupants[0].name = steps[2].occupants[0].name  # the same row changed, as the form saves it
		steps[1].guest_name, steps[2].guest_name = "José Muñoz", "Other"
		kept = []
		for doc in (self.res, self.theirs):
			for old, new in zip(steps, steps[1:], strict=False):
				kept.append(frappe.get_doc({"doctype": "Version", "ref_doctype": "Reservation", "docname": doc,
					"data": frappe.as_json(get_diff(old, new), indent=None)}).insert(ignore_permissions=True).name)
		data = lambda name: frappe.db.get_value("Version", name, "data")  # noqa: E731
		before = [data(v) for v in kept]
		private = ("Companion", "Renamed", "ZC9988", "99112233", "Mu\\u00f1oz")
		for word in private:
			self.assertIn(word, "".join(before[:3]))
		alias = erase_guest(mine)["alias"]
		after = [frappe.parse_json(data(v)) for v in kept[:3]]
		for word in private:
			self.assertNotIn(word, "".join(data(v) for v in kept[:3]))
		self.assertEqual([after[0]["added"][0][0], after[2]["removed"][0][0]], ["occupants", "occupants"])  # what happened stays
		self.assertIn("id_number", [c[0] for c in after[1]["row_changed"][0][3]])
		# another guest's stay keeps its people; the erased name goes from there too, as one without accents always did
		self.assertEqual([data(v) for v in kept[3:]], [t.replace("Jos\\u00e9 Mu\\u00f1oz", alias) for t in before[3:]])

	def test_erasing_a_guest_clears_an_accented_name_however_it_was_kept(self):
		"""As it is, escaped (JSON) and escaped twice (JSON inside JSON): the history of the account, the log and the
		assistant's chats. Another guest of the same first name stays."""
		from kamra.privacy import erase_guest
		from kamra.savings import log_action

		def kept(name: str) -> dict:
			seen = frappe.as_json({"guest_name": name})
			version = frappe.get_doc({"doctype": "Version", "ref_doctype": "Folio", "docname": "UT-FOLIO", "data": frappe.as_json(
				{"changed": [["guest_name", "", name]]}, indent=None)}).insert(ignore_permissions=True, ignore_links=True)
			log = log_action("ut_accented", "Property", PROP_A, PROP_A, rationale=seen,
			                 before_snapshot={"guest": name}, after_snapshot={"payload": seen})
			chat = frappe.get_doc({"doctype": "Copilot Conversation", "property": PROP_A, "title": name, "messages": frappe.as_json(
				[{"role": "user", "content": name}, {"role": "tool", "content": seen}])}).insert(ignore_permissions=True)
			bell = frappe.get_doc({"doctype": "Kamra Notification", "property": PROP_A, "module": "front-desk",
			                       "subject": f"New booking - {name}"}).insert(ignore_permissions=True)
			said = frappe.get_doc({"doctype": "Comment", "comment_type": "Comment", "reference_doctype": "Reservation",
			                       "reference_name": "UT-RES", "content": f"{name} called"}).insert(ignore_permissions=True, ignore_links=True)
			return {("Version", version.name): ["data"], ("Copilot Conversation", chat.name): ["title", "messages"],
			        ("Kamra Notification", bell.name): ["subject"], ("Comment", said.name): ["content"],
			        ("Agent Action Log", log): ["rationale", "before_snapshot", "after_snapshot"]}

		def text(rows: dict) -> list[str]:
			return [frappe.db.get_value(*row, field) for row, fields in rows.items() for field in fields]

		guest = make_guest("Álvaro Muñoz")  # an accent on the first letter: one escaped form is the end of the other
		mine, other = kept("Álvaro Muñoz"), kept("Álvaro Núñez")
		was = text(other)
		self.assertTrue(all("Mu" in t for t in text(mine)))
		alias = erase_guest(guest)["alias"]
		for field in text(mine):
			self.assertNotIn("Mu", field)
			self.assertIn(alias, field)
			if field[:1] in "{[":
				frappe.parse_json(field)  # and it still reads
		self.assertEqual(text(other), was)

	def test_erasing_a_guest_clears_the_bell_and_their_special_requests(self):
		"""As the system writes the name and as a person does, without the accents: in the notifications and in the special
		requests of their stays, with their history. Others stay: the same first name, or a name that holds this one."""
		from kamra.notifications import record
		from kamra.privacy import erase_guest

		def stay(name: str, asks: str, day: int = 5) -> tuple[str, str]:
			guest = make_guest(name)
			res = make_reservation(PROP_A, self.rt, d(day), d(day + 1), guest=guest)
			res.special_requests = asks
			res.save()
			res.special_requests = asks + "."  # two in the history
			res.save()
			record(PROP_A, "front-desk", f"UT llega {name}", doctype="Reservation", name=res.name)
			return guest, res.name

		def text(res: str) -> str:
			bell = frappe.get_all("Kamra Notification", {"reference_name": res}, pluck="subject")
			self.assertTrue(any("UT llega" in b for b in bell))
			versions = frappe.get_all("Version", {"ref_doctype": "Reservation", "docname": res}, pluck="data")
			self.assertTrue(versions)
			return frappe.as_json([bell, frappe.db.get_value("Reservation", res, "special_requests"),
			                       [frappe.parse_json(v) for v in versions]], ensure_ascii=False)

		guest, mine = stay("José Muñoz", "Cuna para José Muñoz; la paga JOSE MUNOZ, con José Núñez")
		others = [stay(name, f"Cuna para {name}, amigo de José Muñoz", day)[1]
		          for name, day in (("José Núñez", 6), ("José Muñoz Gómez", 7))]
		record(PROP_A, "front-desk", "UT llega Jose Munoz, sin reserva")
		was = [text(o) for o in others]
		alias = erase_guest(guest)["alias"]
		left = text(mine)
		for name in ("José Muñoz", "JOSE MUNOZ"):
			self.assertNotIn(name, left)
		self.assertEqual(frappe.db.get_value("Reservation", mine, "special_requests"),
		                 f"Cuna para {alias}; la paga {alias}, con José Núñez.")
		self.assertTrue(frappe.db.exists("Kamra Notification", {"subject": f"UT llega {alias}, sin reserva"}))
		self.assertEqual([text(o).replace(alias, "José Muñoz") for o in others], was)
		self.assertEqual([frappe.db.get_value("Reservation", o, "special_requests") for o in others],
		                 [f"Cuna para {n}, amigo de José Muñoz." for n in ("José Núñez", "José Muñoz Gómez")])

	def test_equal_pictures_of_one_stay_or_profile_go_one_at_a_time(self):
		one, two = (r["row"] for r in api.update_occupants(self.res, [
			{"full_name": "UT Third", "age": 40}, {"full_name": "UT Fourth", "age": 41}])["rows"])
		api.upload_id_document(self.res, photo())
		for row in (one, two):  # as it is kept, so that the three are the same bytes
			api.upload_occupant_id(self.res, row, photo())
		self.person("Hotel Admin")
		for row, left in ((one, (None, two)), (None, (two,))):
			remove_stay_document(self.res, row)
			self.committed()
			self.assertEqual(len(self.files("Reservation", self.res)), len(left))
			for other in left:
				self.assertTrue(api.id_document_image(self.res, other)["data"])
			with self.assertRaises(frappe.ValidationError):
				api.id_document_image(self.res, row)
		remove_stay_document(self.res, two)
		self.assertEqual(self.files("Reservation", self.res), [])

		for kind in ("id", "visa", "address"):
			save_guest_file(self.guest, kind, photo())
		remove_guest_file(self.guest, "visa")
		self.committed()
		for kind in ("id", "address"):
			self.assertTrue(guest_file(self.guest, kind)["data"])
		with self.assertRaises(frappe.ValidationError):
			guest_file(self.guest, "visa")
		self.assertEqual(len(self.files("Guest", self.guest)), 2)

	def test_it_is_written_down_without_the_picture_the_number_or_the_file(self):
		row = api.update_occupants(self.res, [{"full_name": "UT Third", "age": 40}])["rows"][0]["row"]
		api.upload_id_document(self.res, photo())
		api.upload_occupant_id(self.res, row, photo(10))
		save_guest_file(self.guest, "visa", photo(30))
		names = [f.file_name for f in self.files("Reservation", self.res) + self.files("Guest", self.guest)]
		self.assertEqual(len(names), 3)
		admin = self.person("Hotel Admin")
		remove_stay_document(self.res)
		remove_stay_document(self.res, row)
		remove_guest_file(self.guest, "visa")
		for doctype, name, said in (("Reservation", self.res, 2), ("Guest", self.guest, 1)):
			written = frappe.get_all("Comment", {"reference_doctype": doctype, "reference_name": name},
				["content", "owner", "creation"])
			mine = [c for c in written if GONE in c.content]
			self.assertEqual([c.owner for c in mine], [admin] * said)
			logged = frappe.get_all("Agent Action Log", {"reference_doctype": doctype, "reference_name": name}, pluck="rationale")
			for text in [*(c.content or "" for c in written), *(x or "" for x in logged)]:
				self.assertFalse([n for n in (*names, "AB123456") if n in text], text)
		self.assertFalse(frappe.db.exists("Deleted Document", {"deleted_doctype": "File", "deleted_name": ("in", names)}))

	def test_check_in_asks_for_it_again_and_takes_the_right_one(self):
		frappe.db.set_value("Guest", self.guest, "id_number", None)

		def asked():
			return checkin.checkin_flow(self.res)["ids"]["missing"]
		api.upload_id_document(self.res, photo())
		self.assertNotIn("UT Mine", asked())
		self.person("Hotel Admin")
		remove_stay_document(self.res)
		self.assertIn("UT Mine", asked())
		self.assertTrue(api.reservation_detail(self.res)["warnings"]["id_document_missing"])
		self.person("Front Desk")
		api.upload_id_document(self.res, photo(200))
		self.assertNotIn("UT Mine", asked())
		self.assertTrue(api.id_document_image(self.res)["data"])

	def test_the_one_that_replaced_it_is_not_deleted(self):
		"""The admin looks at the wrong one while the desk puts the right one in its place."""
		api.upload_id_document(self.res, photo())
		save_guest_file(self.guest, "address", photo())
		seen = next(x["file"] for x in api.reservation_detail(self.res)["documents"] if not x["guest"])
		shown = guest_documents(self.guest)["pictures"]["address"]
		api.upload_id_document(self.res, photo(200))
		save_guest_file(self.guest, "address", photo(200))
		self.person("Hotel Admin")
		with self.assertRaises(frappe.ValidationError):
			remove_stay_document(self.res, None, seen)
		with self.assertRaises(frappe.ValidationError):
			remove_guest_file(self.guest, "address", shown)
		self.assertTrue(api.id_document_image(self.res)["data"] and guest_file(self.guest, "address")["data"])
		docs = {x["kind"]: x["file"] for x in api.reservation_detail(self.res)["documents"]}
		remove_stay_document(self.res, None, docs["id"])
		remove_guest_file(self.guest, "address", docs["address"])
		self.assertEqual(api.reservation_detail(self.res)["documents"], [])

	def test_the_register_saved_from_an_older_screen_does_not_bring_it_back(self):
		row = api.update_occupants(self.res, [{"full_name": "UT Third", "age": 40}])["rows"][0]["row"]
		url = api.upload_occupant_id(self.res, row, photo())["file"]
		person = {"row": row, "full_name": "UT Third", "age": 41}
		self.assertEqual(api.update_occupants(self.res, [{**person, "id_file": None}])["rows"][0]["id_file"], url)
		row = person["row"] = frappe.get_doc("Reservation", self.res).occupants[0].name
		self.person("Hotel Admin")
		remove_stay_document(self.res, row)
		self.assertIsNone(api.update_occupants(self.res, [{**person, "id_file": url}])["rows"][0]["id_file"])

	def test_a_filter_in_place_of_the_guest_empties_no_profile(self):
		for guest in (self.guest, self.other):
			save_guest_file(guest, "photo", photo())
		self.person("Front Desk")
		with self.assertRaises(frappe.ValidationError):
			remove_guest_file({"name": ["in", [self.guest, self.other]]}, "photo")
		self.assertTrue(all(frappe.db.get_value("Guest", g, "photo") for g in (self.guest, self.other)))

	def test_a_list_opened_before_the_id_was_replaced_is_not_saved_over_it(self):
		guest = {"full_name": "UT Third", "age": 40}
		row = api.update_occupants(self.res, [guest])["rows"][0]["row"]
		first = {**guest, "row": row, "id_file": api.upload_occupant_id(self.res, row, photo())["file"]}
		now = api.update_occupants(self.res, [first])["rows"][0]["row"]  # another screen saved the list
		new = api.upload_occupant_id(self.res, now, photo(200))["file"]
		with self.assertRaises(frappe.ValidationError):
			api.update_occupants(self.res, [first])
		self.assertEqual(frappe.db.get_value("Stay Occupant", {"parent": self.res}, "id_file"), new)
		self.assertTrue(self.on_disk(new))

	def test_a_row_of_another_stay_deletes_nothing(self):
		row = api.update_occupants(self.theirs, [{"full_name": "UT Third", "age": 40}])["rows"][0]["row"]
		api.upload_occupant_id(self.theirs, row, photo())
		self.person("Hotel Admin")
		with self.assertRaises(frappe.ValidationError):
			remove_stay_document(self.res, row)
		self.assertEqual(len(self.files("Reservation", self.theirs)), 1)
