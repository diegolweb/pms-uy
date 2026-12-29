"""86C: «Descargar CSV para el Ministerio del Interior» (kamra_uy/guest_register.py). Lo que no puede pasar: que falte alguien, que alguien salga
dos veces (el portal rechaza el archivo entero), dar por registrado lo que solo se descargó, y que completar datos para el
portal mueva dinero. Gente inventada. `bench run-tests --module kamra_uy.tests.test_guest_register`."""

from datetime import timedelta
from unittest.mock import patch

import frappe
from frappe.utils import add_days, now_datetime, nowdate
from kamra.api import update_occupants
from kamra.privacy import erase_guest
from kamra.tests.audit_fixtures import d, ensure_user, make_guest, make_reservation, make_room

from kamra_uy import guest_register as reg
from kamra_uy.fiscal import connector, model
from kamra_uy.fiscal.tests.test_connector import FiscalCase
from kamra_uy.localization import uruguay
from kamra_uy.patches.v1_0 import nacimiento_obligatorio
from kamra_uy.payments.tests.fixtures import PROP

DESK, MAID = "registro-recepcion-ut@example.com", "registro-limpieza-ut@example.com"
ROBOT = "registro-asistente-ut@example.com"
ANA = {"last_name": "Ferro", "full_name": "Ana Ferro", "gender": "Female", "id_type": "DNI", "id_number": "30.111.222",
       "nationality": "Argentine", "uy_document_country": "Argentina"}
BRUNO = {"full_name": "Bruno Ferro", "gender": "Male", "nationality": "Argentine", "id_type": "DNI", "id_number": "30111333"}


class GuestRegisterCase(FiscalCase):
	def setUp(self):
		super().setUp()
		self._stack.enter_context(patch.object(model, "AUTO_CFE", False))
		frappe.db.set_value("Property", PROP, reg.BIRTH_REQUIRED, 0)
		self.n = 0

	def house(self, hours=2, status="Checked In", occupants=(), guest=None, first="Ana", adults=None, **fields):
		"""Una estadía que entró hace `hours` horas, en su habitación."""
		self.n += 1
		number = f"9{self.n:02d}"
		name = guest or make_guest(first, **{**ANA, **fields})
		res = make_reservation(PROP, self.rt, d(0), d(2), room=make_room(PROP, self.rt, number), guest=name,
		                       adults=adults or 1 + len(occupants), occupants=[dict(o) for o in occupants])
		came = now_datetime() - timedelta(hours=hours)
		frappe.db.set_value("Reservation", res.name, {
			"status": status, "actual_check_in": came if status in reg.IN else None, "check_in_date": came.date(),
			"check_out_date": add_days(nowdate(), 3),
			"actual_check_out": now_datetime() if status == "Checked Out" else None}, update_modified=False)
		return res.name

	def row(self, res, name):
		return frappe.db.get_value("Stay Occupant", {"parent": res, "full_name": name})

	def listed(self):
		return {p["name"]: p for p in reg.state(PROP)["people"]}

	def lines(self, file):
		return [x.split(";") for x in file["content"].split("\n")]


class TestWhoGoes(GuestRegisterCase):
	def test_everybody_who_came_in_and_nobody_else(self):
		self.house(occupants=[BRUNO, {"full_name": "Nina Ferro", "gender": "Female", "nationality": "Argentine", "age": 6,
		                             "id_type": "DNI", "id_number": "50111444"}])
		self.house(first="Salió", id_number="1", status="Checked Out")
		self.house(first="Cancelada", id_number="2", status="Cancelled")
		self.house(first="Futura", id_number="3", status="Confirmed")
		self.house(first="Vieja", id_number="4", hours=24 * 61)
		self.house(first="Límite", id_number="5", hours=24 * 60)
		self.assertEqual(set(self.listed()), {"Ana Ferro", "Bruno Ferro", "Nina Ferro", "Salió Ferro", "Límite Ferro"})
		file = self.lines(reg.download(PROP))
		self.assertEqual(len(file), 5)
		today = f"{now_datetime() - timedelta(hours=2):%d-%m-%Y}"
		leaves = "-".join(reversed(str(add_days(nowdate(), 3)).split("-")))
		self.assertEqual(next(x for x in file if x[5] == "Nina"),
		                 ["50111444", "AR", "CI", "Ferro", "", "Nina", "", "F", "AR", "AR", "", today, leaves, "901"])
		self.assertEqual(next(x for x in file if x[5] == "Salió")[12], f"{now_datetime():%d-%m-%Y}")

	def test_who_comes_later_has_their_own_day_and_who_is_yet_to_come_waits(self):
		res = self.house(hours=24 * 70, occupants=[
			{**BRUNO, "arrived_at": now_datetime() - timedelta(hours=1)},
			{**BRUNO, "full_name": "Carla Ferro", "id_number": "8", "arrived_at": now_datetime() + timedelta(days=1)}])
		people = self.listed()
		self.assertEqual(set(people), {"Bruno Ferro"})  # el titular entró hace 70 días
		self.assertEqual(people["Bruno Ferro"]["check_in"], str((now_datetime() - timedelta(hours=1)).date()))
		self.assertEqual(reg.state(PROP)["nameless"], [])
		self.assertTrue(res)

	def test_somebody_nobody_wrote_down_is_said_until_nobody_else_came(self):
		res = self.house(adults=2, hours=13)
		state = reg.state(PROP)
		self.assertEqual([(n["reservation"], n["count"], n["overdue"]) for n in state["nameless"]], [(res, 1, True)])
		self.assertTrue(state["people"][0]["overdue"])
		self.assertEqual(reg.pending(PROP)["count"], 2)
		self.assertEqual(reg.nobody_else(res)["nameless"], [])
		self.assertEqual(reg.pending(PROP)["count"], 1)

	def test_the_main_guest_on_the_register_too_is_one_person(self):
		self.house(adults=2, occupants=[{**BRUNO, "full_name": "Ferro Ana María", "id_number": "30111222"}])
		self.assertEqual(set(self.listed()), {"Ana Ferro"})
		self.assertEqual(reg.state(PROP)["nameless"][0]["count"], 1)

	def test_a_namesake_or_a_child_with_the_parents_document_is_never_lost(self):
		# la reserva era para una persona: antes se tomaban por el titular apuntado dos veces, y nadie los veía
		self.house(adults=1, occupants=[{**BRUNO, "full_name": "Ana Ferro", "id_number": "99888777"},
		                                {**BRUNO, "full_name": "Nina Ferro", "id_number": "30111222"}])
		people = [(p["name"], p["ready"], bool(p["same_as"])) for p in reg.state(PROP)["people"]]
		self.assertEqual(people, [("Ana Ferro", True, False), ("Ana Ferro", True, False), ("Nina Ferro", False, True)])

	def test_a_child_with_the_parents_name_is_seen_though_the_booking_was_for_one(self):
		res = self.house(adults=1, occupants=[{"full_name": "Ana Ferro", "age": 9}])
		self.assertEqual([p["row"] for p in reg.state(PROP)["people"]], [None, self.row(res, "Ana Ferro")])

	def test_nobody_else_came_holds_for_how_many_they_were(self):
		res = self.house(adults=2)
		reg.nobody_else(res)
		update_occupants(res, [{**BRUNO}])
		frappe.db.set_value("Reservation", res, "adults", 3)
		self.assertEqual([n["count"] for n in reg.state(PROP)["nameless"]], [1])
		self.assertEqual(reg.nobody_else(res)["nameless"], [])

	def test_nobody_else_came_is_undone_and_speaks_again_if_more_come(self):
		res = self.house(adults=3)
		reg.nobody_else(res)
		frappe.db.set_value("Reservation", res, "adults", 4)
		self.assertEqual([n["count"] for n in reg.state(PROP)["nameless"]], [1])
		state = reg.nobody_else(res)
		self.assertEqual((state["nameless"], len(state["registered"])), ([], 1))
		state = reg.back_to_list(PROP, [state["registered"][0]["entry"]])
		self.assertEqual(([n["count"] for n in state["nameless"]], state["registered"]), ([3], []))

	def test_one_document_in_two_rooms_goes_once(self):
		guest = make_guest("Ana", **ANA)
		self.house(guest=guest)
		self.house(guest=guest)
		people = reg.state(PROP)["people"]
		self.assertEqual([p["ready"] for p in people], [True, False])
		self.assertEqual(people[1]["same_as"], {"name": "Ana Ferro", "room": "901"})
		self.assertEqual(len(self.lines(reg.download(PROP))), 1)
		self.assertEqual([p["ready"] for p in reg.state(PROP)["people"]], [False])


class TestDownloads(GuestRegisterCase):
	def test_nobody_goes_twice_even_after_the_desk_saves_the_list_again(self):
		res = self.house(occupants=[BRUNO])
		file = reg.download(PROP)
		self.assertRaises(frappe.ValidationError, reg.download, PROP)
		update_occupants(res, [{"row": self.row(res, "Bruno Ferro"), "full_name": "Bruno Ferro", "phone": "+59899123456"}])
		self.assertEqual(self.listed(), {})
		self.assertEqual(reg.pending(PROP)["count"], 2)  # descargado no es registrado
		self.assertEqual(reg.download_again(file["file"])["content"], file["content"])
		state = reg.answer(file["file"], 1)
		self.assertEqual((state["files"], state["people"], len(state["registered"])), ([], [], 2))
		self.assertEqual(reg.pending(PROP)["count"], 0)
		self.assertRaises(frappe.ValidationError, reg.download, PROP)

	def test_an_error_gives_them_back_with_the_line_they_had(self):
		self.house(occupants=[BRUNO])
		file = reg.download(PROP)["file"]
		self.assertEqual([p["line"] for p in reg.state(PROP)["files"][0]["people"]], [1, 2])
		state = reg.answer(file, 0)
		self.assertEqual([(p["name"], p["error_line"], p["ready"]) for p in state["people"]],
		                 [("Ana Ferro", 1, True), ("Bruno Ferro", 2, True)])
		reg.answer(file, 1)  # una segunda respuesta, de otra pantalla, no la cambia
		self.assertEqual(len(reg.state(PROP)["people"]), 2)
		self.assertEqual(len(self.lines(reg.download(PROP))), 2)

	def test_already_on_the_portal_asks_for_nothing_and_can_be_undone(self):
		res = self.house(id_number="", gender="", occupants=[{"full_name": "Bruno Ferro"}])
		self.assertFalse(reg.state(PROP)["ever_downloaded"])
		state = reg.already_registered(PROP, [{"reservation": res}, {"reservation": res, "row": self.row(res, "Bruno Ferro")}])
		self.assertEqual((state["people"], len(state["registered"])), ([], 2))
		self.assertEqual(reg.pending(PROP)["count"], 0)
		# el documento llega después: sigue siendo la misma persona
		reg.save_person(res, {"document": "30111333", "gender": "Male"}, self.row(res, "Bruno Ferro"))
		self.assertEqual(reg.state(PROP)["people"], [])
		back = reg.back_to_list(PROP, [state["registered"][0]["entry"]])
		self.assertEqual((len(back["people"]), len(back["registered"])), (1, 1))

	def test_a_whole_room_is_marked_though_two_share_the_name_or_the_document(self):
		twin = {"full_name": "Juan Paz", "gender": "Male", "nationality": "Argentine"}
		res = self.house(adults=3, occupants=[twin, twin, BRUNO, {**BRUNO, "full_name": "Nina Ferro"}])
		rows = [None, *frappe.get_all("Stay Occupant", filters={"parent": res}, pluck="name")]
		state = reg.already_registered(PROP, [{"reservation": res, "row": r} for r in rows])
		self.assertEqual((state["people"], len(state["registered"])), ([], 5))
		nina = next(r for r in state["registered"] if r["name"] == "Nina Ferro")
		self.assertEqual(nina["row"], self.row(res, "Nina Ferro"))
		self.assertEqual([p["name"] for p in reg.back_to_list(PROP, [nina["entry"]])["people"]], ["Nina Ferro"])

	def test_marking_the_child_never_marks_the_parent_of_the_same_name(self):
		res = self.house(adults=2, occupants=[{"full_name": "Ana Ferro", "gender": "Female", "nationality": "Argentine"}])
		child = {"reservation": res, "row": self.row(res, "Ana Ferro")}
		for _again in range(2):  # el segundo toque no hace nada, y no da error
			state = reg.already_registered(PROP, [child])
			self.assertEqual([p["row"] for p in state["people"]], [None])
			self.assertEqual([p["row"] for p in state["registered"]], [child["row"]])
		self.assertEqual(self.lines(reg.download(PROP))[0][0], "30111222")  # el padre baja en el archivo
		# la lista se guarda otra vez, con el documento del hijo: sigue siendo él
		update_occupants(res, [{**child, "full_name": "Ana Ferro", "id_type": "DNI", "id_number": "50111444"}])
		state = reg.state(PROP)
		self.assertEqual([p["row"] for p in state["registered"]], [self.row(res, "Ana Ferro")])
		state = reg.back_to_list(PROP, [state["registered"][0]["entry"]])
		self.assertEqual([p["row"] for p in state["people"]], [self.row(res, "Ana Ferro")])

	def test_two_with_one_name_have_each_their_line_of_the_file_with_the_error(self):
		self.house(adults=2, occupants=[{**BRUNO, "full_name": "Ana Ferro", "gender": "Female"}])
		state = reg.answer(reg.download(PROP)["file"], 0)
		self.assertEqual([(p["row"] is None, p["error_line"]) for p in state["people"]], [(True, 1), (False, 2)])

	def test_a_new_check_out_is_said_until_it_is_done(self):
		res = self.house()
		reg.answer(reg.download(PROP)["file"], 1)
		self.assertEqual(reg.state(PROP)["changes"], [])
		later = str(add_days(nowdate(), 6))
		frappe.db.set_value("Reservation", res, "check_out_date", later)
		change = reg.state(PROP)["changes"][0]
		self.assertEqual((change["name"], change["was"], change["now"]), ("Ana Ferro", str(add_days(nowdate(), 3)), later))
		self.assertEqual(reg.check_out_changed(change["entry"], later)["changes"], [])

	def test_the_date_of_birth_is_asked_for_in_every_hotel_and_can_be_turned_off(self):
		self.house()
		self.assertTrue(self.listed()["Ana Ferro"]["ready"])
		self.assertEqual(frappe.new_doc("Property").get(reg.BIRTH_REQUIRED), 1)
		nacimiento_obligatorio.execute()
		self.assertEqual(self.listed()["Ana Ferro"]["missing"], ["birth"])
		self.assertTrue(uruguay.locale(frappe.get_cached_doc("Property", PROP))["guest_register_birth"])
		self.assertRaises(frappe.ValidationError, reg.download, PROP)

	def test_the_desk_may_and_housekeeping_may_not(self):
		res = self.house()
		ensure_user(DESK, ["Front Desk"])
		ensure_user(MAID, ["Housekeeping"])
		ensure_user(ROBOT, ["Kamra Agent"])
		self.addCleanup(frappe.set_user, "Administrator")
		frappe.set_user(ROBOT)  # nosemgrep: frappe-setuser -- el papel que se prueba
		for fn, args in ((reg.pending, (PROP,)), (reg.state, (PROP,)), (reg.download, (PROP,)), (reg.person, (res,))):
			self.assertRaises(frappe.PermissionError, fn, *args)
		frappe.set_user(MAID)  # nosemgrep: frappe-setuser -- el papel que se prueba
		for fn, args in ((reg.pending, (PROP,)), (reg.state, (PROP,)), (reg.download, (PROP,)), (reg.person, (res,)),
		                 (reg.save_person, (res, {"gender": "Male"})), (reg.already_registered, (PROP, [{"reservation": res}])),
		                 (reg.back_to_list, (PROP, [])), (reg.nobody_else, (res,)), (reg.answer, ("x", 1)),
		                 (reg.download_again, ("x",)), (reg.check_out_changed, ("x", nowdate()))):
			self.assertRaises(frappe.PermissionError, fn, *args)
		frappe.set_user(DESK)  # nosemgrep: frappe-setuser -- el papel que se prueba
		reg.save_person(res, {"first_names": "Ana María", "last_names": "Ferro", "residence": "Brazil", "birth": "1980-01-02"})
		reg.person(res)
		reg.answer(reg.download(PROP)["file"], 1)

	def test_erasing_a_guest_reaches_what_the_register_keeps(self):
		res = self.house(occupants=[BRUNO])
		reg.save_person(res, {"first_names": "Bruno Luis", "last_names": "Ferro", "birth": "2001-02-03"}, self.row(res, "Bruno Ferro"))
		reg.save_person(res, {"first_names": "Ana", "last_names": "Ferro Gil"})
		reg.answer(reg.download(PROP)["file"], 1)
		guest = frappe.db.get_value("Reservation", res, "guest")
		alias = erase_guest(guest)["alias"]
		self.assertFalse(frappe.db.get_value("Guest", guest, reg.NAMES_OK))
		o = frappe.db.get_value("Stay Occupant", {"parent": res}, ["uy_first_names", "uy_last_names", "date_of_birth"])
		self.assertEqual([x for x in o if x], [])
		rows = frappe.get_all(reg.ENTRY, filters={"reservation": res}, fields=["main", "person_name", "mark"])
		self.assertEqual([r.mark for r in rows if r.mark], [])
		self.assertEqual([r.person_name for r in rows if r.main], [alias])
		self.assertEqual(self.listed(), {})  # y no vuelve a la lista


class TestOneProfileInTwoRooms(GuestRegisterCase):
	"""Un grupo con un solo titular: la ficha es la de las dos habitaciones hasta que se escribe el documento de cada uno."""

	def setUp(self):
		super().setUp()
		self.guest = make_guest("Ana", **{**ANA, "gender": ""})
		self.first, self.second = self.house(guest=self.guest), self.house(guest=self.guest)

	def test_what_is_written_for_one_room_is_never_the_other_rooms(self):
		kept = ["full_name", "gender", "date_of_birth", "residence_country"]
		before = frappe.db.get_value("Guest", self.guest, kept)
		for values in ({"first_names": "Raúl", "last_names": "Otro"}, {"gender": "Male"}, {"birth": "1980-01-02"},
		               {"residence": "Brazil"}):
			with self.assertRaisesRegex(frappe.ValidationError, " 901\\."):
				reg.save_person(self.second, values)
		self.assertEqual(frappe.db.get_value("Guest", self.guest, kept), before)
		reg.save_person(self.second, {"first_names": "Ana", "last_names": "Ferro"})  # el nombre que ya tiene
		self.assertEqual(frappe.db.get_value("Guest", self.guest, kept), before)

	def rita(self, res):
		"""«Finalizar el check-in» de esa habitación, con el documento de quien está de verdad."""
		from kamra.guest_documents import own_profile

		given = {"id_type": "DNI", "id_number": "30.555.666", "nationality": "Argentine"}
		guest = own_profile(frappe.get_doc("Reservation", res), given, "Argentina", at_desk=True)
		frappe.db.set_value("Guest", guest, {**given, "uy_document_country": "Argentina"})
		self.assertNotEqual(guest, self.guest)

	def test_the_line_goes_with_the_document_to_the_room_where_that_person_is(self):
		"""Ana reserva la 901 y la 902 y está en la 902. Baja «Ana, 901», el portal lo acepta, y después se escribe Rita en la 901."""
		for way in ("file", "hand"):
			with self.subTest(way=way):
				frappe.db.savepoint("way")
				frappe.db.set_value("Guest", self.guest, "gender", "Female")
				if way == "file":
					self.assertEqual(self.lines(reg.download(PROP))[0][-1], "901")
					file = reg.state(PROP)["files"][0]["name"]
				else:
					reg.already_registered(PROP, [{"reservation": self.first}])
				self.rita(self.first)
				if way == "file":  # sin contestar todavía: el mismo archivo, con Ana en su habitación
					self.assertEqual([(x[0], x[-1]) for x in self.lines(reg.download_again(file))], [("30111222", "902")])
					reg.answer(file, 1)
				reg.save_person(self.first, {"first_names": "Rita", "last_names": "Sosa", "gender": "Female"})
				state = reg.state(PROP)
				self.assertEqual([(p["name"], p["reservation"], p["ready"]) for p in state["people"]], [("Rita Sosa", self.first, True)])
				self.assertEqual([(p["name"], p["reservation"]) for p in state["registered"]], [("Ana Ferro", self.second)])
				self.assertEqual(state["changes"], [])
				self.assertEqual(frappe.db.get_value(reg.ENTRY, state["registered"][0]["entry"], "person_name"), "Ana Ferro")
				self.assertEqual([(x[0], x[3], x[-1]) for x in self.lines(reg.download(PROP))], [("30555666", "Sosa", "901")])
				ana = reg.back_to_list(PROP, [state["registered"][0]["entry"]])["people"]
				self.assertEqual([(p["name"], p["reservation"]) for p in ana], [("Ana Ferro", self.second)])
				frappe.db.rollback(save_point="way")

	def test_who_booked_and_has_not_come_yet_keeps_the_line(self):
		frappe.db.set_value("Guest", self.guest, "gender", "Female")
		frappe.db.set_value("Reservation", self.second, "status", "Confirmed")
		reg.answer(reg.download(PROP)["file"], 1)
		self.rita(self.first)
		state = reg.state(PROP)  # con el nombre de quien reservó: se pregunta, aunque la otra no haya entrado
		self.assertEqual([(p["reservation"], p["missing"]) for p in state["people"]], [(self.first, ["names", "sex"])])
		self.assertEqual(state["registered"], [])
		frappe.db.set_value("Reservation", self.second, "status", "Checked In")
		self.assertEqual([p["reservation"] for p in reg.state(PROP)["registered"]], [self.second])

	def test_a_file_with_an_error_shows_the_line_where_that_person_is(self):
		frappe.db.set_value("Guest", self.guest, "gender", "Female")
		file = reg.download(PROP)["file"]
		self.rita(self.first)
		people = reg.answer(file, 0)["people"]
		self.assertEqual([(p["reservation"], p["error_line"]) for p in people], [(self.first, None), (self.second, 1)])

	def test_two_rooms_marked_by_hand_are_two_people(self):
		"""Las dos estaban en el portal: la que recibe después su documento sigue, y cada una se deshace sola."""
		reg.already_registered(PROP, [{"reservation": self.first}, {"reservation": self.second}])
		self.rita(self.first)
		reg.save_person(self.first, {"first_names": "Rita", "last_names": "Sosa", "gender": "Female"})
		state = reg.state(PROP)
		self.assertEqual((state["people"], {p["name"]: p["reservation"] for p in state["registered"]}),
		                 ([], {"Rita Sosa": self.first, "Ana Ferro": self.second}))
		frappe.db.savepoint("pair")
		frappe.db.set_value("Guest", self.guest, "id_number", "••••••.222")  # Ana sale, y su número se tapa
		self.assertEqual((reg.state(PROP)["people"], len(reg.state(PROP)["registered"])), ([], 2))
		ana = next(p["entry"] for p in state["registered"] if p["name"] == "Ana Ferro")
		state = reg.back_to_list(PROP, [ana])
		self.assertEqual([[p["name"] for p in state[k]] for k in ("people", "registered")], [["Ana Ferro"], ["Rita Sosa"]])
		frappe.db.rollback(save_point="pair")
		erase_guest(self.guest)  # y borrar a Ana no devuelve a Rita a la lista
		state = reg.state(PROP)
		self.assertEqual((state["people"], len(state["registered"])), ([], 2))
		self.assertEqual(frappe.get_all(reg.ENTRY, filters={"reservation": self.first}, pluck="person_name"), ["Rita Sosa"])

	def test_undoing_someone_in_a_file_and_by_hand_undoes_both(self):
		frappe.db.set_value("Guest", self.guest, "gender", "Female")
		reg.answer(reg.download(PROP)["file"], 1)
		reg.already_registered(PROP, [{"reservation": self.second}])
		self.rita(self.first)
		state = reg.state(PROP)
		self.assertEqual([p["reservation"] for p in state["registered"]], [self.second])
		state = reg.back_to_list(PROP, [state["registered"][0]["entry"]])
		self.assertEqual((len(state["people"]), state["registered"]), (2, []))

	def test_erasing_who_booked_while_the_other_still_has_their_name(self):
		frappe.db.set_value("Guest", self.guest, "gender", "Female")
		for hidden in (False, True):  # con el número entero, y con él ya tapado a la salida
			with self.subTest(hidden=hidden):
				frappe.db.savepoint("way")
				reg.answer(reg.download(PROP)["file"], 1)
				self.rita(self.first)
				if hidden:
					frappe.db.set_value("Guest", self.guest, "id_number", "••••••.222")
				alias = erase_guest(self.guest)["alias"]
				state = reg.state(PROP)
				self.assertEqual([p["reservation"] for p in state["people"]], [self.first])  # Rita no ha bajado
				self.assertEqual([(p["name"], p["reservation"]) for p in state["registered"]], [(alias, self.second)])
				rows = frappe.get_all(reg.ENTRY, fields=["person_name", "mark"])
				self.assertEqual([r for r in rows if r.mark or r.person_name != alias], [])
				frappe.db.rollback(save_point="way")

	def test_erasing_the_other_person_with_the_number_of_who_booked_hidden(self):
		frappe.db.set_value("Guest", self.guest, "gender", "Female")
		reg.answer(reg.download(PROP)["file"], 1)
		self.rita(self.first)
		reg.save_person(self.first, {"first_names": "Rita", "last_names": "Sosa"})
		frappe.db.set_value("Guest", self.guest, "id_number", "••••••.222")
		self.assertEqual([p["reservation"] for p in reg.state(PROP)["registered"]], [self.second])
		erase_guest(frappe.db.get_value("Reservation", self.first, "guest"))
		self.assertEqual([(p["name"], p["reservation"]) for p in reg.state(PROP)["registered"]], [("Ana Ferro", self.second)])

	def test_erasing_who_was_moved_out_of_a_line_leaves_it_to_its_owner(self):
		frappe.db.set_value("Guest", self.guest, "gender", "Female")
		reg.answer(reg.download(PROP)["file"], 1)
		self.rita(self.first)
		reg.save_person(self.first, {"first_names": "Rita", "last_names": "Sosa"})
		erase_guest(frappe.db.get_value("Reservation", self.first, "guest"))
		self.assertEqual([(p["name"], p["reservation"]) for p in reg.state(PROP)["registered"]], [("Ana Ferro", self.second)])
		erase_guest(self.guest)
		rows = frappe.get_all(reg.ENTRY, filters={"reservation": self.first}, fields=["person_name", "mark"])
		self.assertEqual([r.mark for r in rows if r.mark or r.person_name == "Ana Ferro"], [])

	def test_whose_document_it_is_can_always_be_finished(self):
		"""La otra habitación todavía no llegó, o está dentro y repite el documento: al titular se le pone lo que le falta."""
		for status in ("Confirmed", "Checked In"):
			with self.subTest(status=status):
				frappe.db.set_value("Reservation", self.second, "status", status)
				frappe.db.set_value("Guest", self.guest, {"gender": "", "date_of_birth": None, "residence_country": None,
				                                          "first_name": "Ana María", "full_name": "Ana María Ferro", reg.NAMES_OK: None})
				self.assertEqual(reg.state(PROP)["people"][0]["missing"], ["names", "sex"])
				reg.save_person(self.first, {"gender": "Female"})
				# la pantalla manda la residencia propuesta con el nombre que se confirma
				reg.save_person(self.first, {"first_names": "Ana María", "last_names": "Ferro", "residence": "Argentina", "birth": "1980-01-02"})
				self.assertTrue(reg.state(PROP)["people"][0]["ready"])
				for values in ({"gender": "Male"}, {"first_names": "Raúl", "last_names": "Otro"}):  # lo ya puesto no se pisa
					with self.assertRaisesRegex(frappe.ValidationError, " 902\\."):
						reg.save_person(self.first, values)

	def test_a_borrowed_name_is_asked_until_the_desk_says_it_is_right(self):
		self.assertEqual([p["missing"] for p in reg.state(PROP)["people"]], [["sex"], ["sex"]])
		other = make_guest("Ana", **{**ANA, "id_number": "30999888"})
		frappe.db.set_value("Guest", self.guest, "gender", "Female")
		frappe.db.set_value("Reservation", self.second, "guest", other)
		self.assertEqual([p["missing"] for p in reg.state(PROP)["people"]], [["names"], ["names"]])
		self.assertFalse(reg.person(self.second)["names_ok"])
		reg.save_person(self.first, {"first_names": "Ana", "last_names": "Ferro"})
		self.assertEqual([p["missing"] for p in reg.state(PROP)["people"]], [[], ["names"]])
		reg.save_person(self.second, {"first_names": "Raúl", "last_names": "Otro"})
		self.assertEqual([(p["name"], p["ready"]) for p in reg.state(PROP)["people"]], [("Ana Ferro", True), ("Raúl Otro", True)])
		self.assertEqual(len(self.lines(reg.download(PROP))), 2)


class TestSameOrAnother(GuestRegisterCase):
	"""Quien ya está en el portal no vuelve a bajar; quien no lo está, no desaparece."""

	def dates(self, res, came, out, status):
		came = now_datetime() - timedelta(days=came)
		frappe.db.set_value("Reservation", res, {"actual_check_in": came, "check_in_date": came.date(), "status": status,
			"check_out_date": add_days(nowdate(), out), "actual_check_out": f"{add_days(nowdate(), out)} 10:00:00"
			if status == "Checked Out" else None}, update_modified=False)

	def seen(self):
		state = reg.state(PROP)
		return [p["reservation"] for p in state["people"]], [p["reservation"] for p in state["registered"]]

	def test_who_left_early_and_came_back_is_registered_again(self):
		first = self.house()
		self.dates(first, 6, 2, "Checked In")
		reg.answer(reg.download(PROP)["file"], 1)
		self.dates(first, 6, -4, "Checked Out")  # y nadie tocó «Hecho» en la salida cambiada
		again = self.house(phone="+59899777001")
		for number in ("30.111.222", "••••••.222"):
			frappe.db.set_value("Guest", frappe.db.get_value("Reservation", first, "guest"), "id_number", number)
			self.assertEqual(self.seen(), ([again], [first]))
		self.assertEqual(self.lines(reg.download(PROP))[0][0], "30111222")

	def test_a_stay_undone_and_booked_again_the_same_day_does_not_go_twice(self):
		guest = make_guest("Ana", **ANA)
		first = self.house(guest=guest, occupants=[BRUNO])
		reg.answer(reg.download(PROP)["file"], 1)
		frappe.db.set_value("Reservation", first, {"status": "Cancelled", "actual_check_in": None})
		again = self.house(guest=guest, occupants=[BRUNO, {**BRUNO, "full_name": "Nina Ferro", "id_number": "50111444"}])
		self.assertEqual(self.seen(), ([again], [again, again]))
		self.assertEqual([p["name"] for p in reg.state(PROP)["people"]], ["Nina Ferro"])
		entry = next(p["entry"] for p in reg.state(PROP)["registered"] if p["name"] == "Ana Ferro")
		self.assertEqual(sorted(p["name"] for p in reg.back_to_list(PROP, [entry])["people"]), ["Ana Ferro", "Nina Ferro"])
		self.dates(again, 2, 2, "Checked In")  # con otra entrada es otro registro (dos días: de 00:00 a 02:00, «hace 2 h» ya es ayer)
		self.assertEqual(self.seen()[1], [])

	def test_another_number_is_another_person_and_a_letter_is_not(self):
		res = self.house()
		guest = frappe.db.get_value("Reservation", res, "guest")
		reg.answer(reg.download(PROP)["file"], 1)
		for number, on_list in (("30.111.223", []), ("30.555.666", [res]), ("••••••.666", [res]), ("••••••.222", [])):
			frappe.db.set_value("Guest", guest, "id_number", number)
			self.assertEqual(self.seen()[0], on_list, number)

	def test_a_name_in_other_letters_is_asked_as_the_document_has_it(self):
		res = self.house(first="Іван", last_name="Петренко", full_name="Іван Петренко")
		self.assertEqual(reg.state(PROP)["people"][0]["missing"], ["names"])
		with self.assertRaisesRegex(frappe.ValidationError, "Latin letters|letras latinas"):
			reg.save_person(res, {"first_names": "Іван", "last_names": "Петренко"})
		self.assertTrue(reg.save_person(res, {"first_names": "Ivan", "last_names": "Petrenko"})["people"][0]["ready"])


class TestCompleting(GuestRegisterCase):
	def money(self, res):
		folios = frappe.get_all("Folio", filters={"reservation": res}, fields=["name", "grand_total", "balance", "modified"],
		                        order_by="name")
		return (frappe.db.get_value("Reservation", res, ["amount_before_tax", "tax_amount", "amount_after_tax"]), folios,
		        frappe.get_all("Folio Charge", filters={"parent": ["in", [f.name for f in folios] or [""]]},
		                       fields=["name", "amount", "gst_rate", "total"], order_by="name"),
		        frappe.db.count(connector.DOCTYPE, {"reservation": res}))

	def in_house(self, **fields):
		from kamra.folio import post_room_night

		res = make_reservation(PROP, self.rt, d(0), d(2), status="Checked In", room=self.room,
		                       guest=make_guest("Ana", **{**ANA, "id_file": "/private/files/ut.png", **fields}), adults=1)
		post_room_night(frappe.get_doc("Reservation", res.name), d(0))
		frappe.db.set_value("Reservation", res.name, "actual_check_in", now_datetime() - timedelta(hours=1),
		                    update_modified=False)
		return res.name

	def test_what_is_only_for_the_portal_moves_no_money(self):
		res = self.in_house(gender="")
		before, asked = self.money(res), len(self.core.calls)
		reg.save_person(res, {"gender": "Female"})
		reg.save_person(res, {"first_names": "Ana María", "last_names": "Ferro Gil", "birth": "1980-01-02"})
		reg.save_person(res, {"residence": "Uruguay"})
		self.assertEqual(self.money(res), before)
		self.assertEqual(len(self.core.calls), asked)
		# y con la residencia uruguaya escrita, el IVA sigue saliendo del documento aunque se vuelva a calcular
		connector.readjust(res)
		self.assertEqual(self.money(res)[0], before[0])
		self.assertEqual(frappe.db.get_value("Reservation", res, "guest_name"), "Ana María Ferro Gil")
		self.assertEqual(self.lines(reg.download(PROP))[0][:11],
		                 ["30111222", "AR", "CI", "Ferro", "Gil", "Ana", "María", "F", "AR", "UY", "02-01-1980"])

	def test_the_document_of_the_main_guest_is_read_and_only_filled_in(self):
		res = self.in_house(id_type="")
		self.assertEqual(set(reg.person(res)["locked"]), {"document", "document_country", "nationality"})
		self.assertRaises(frappe.ValidationError, reg.save_person, res, {"document_country": "Uruguay"})
		before = self.money(res)[0]
		self.assertNotIn("needs_agreement", reg.save_person(res, {"document_type": "DNI"}))
		self.assertEqual(self.money(res)[0], before)
		self.assertTrue(self.listed()["Ana Ferro"]["ready"])

	def without_country(self):
		res = self.in_house()
		frappe.db.set_value("Guest", frappe.db.get_value("Reservation", res, "guest"), {
			"uy_document_country": None, "id_type": "Other"}, update_modified=False)
		return res

	def test_a_document_that_changes_the_tax_says_how_much_before_saving(self):
		res = self.without_country()
		before = self.money(res)
		said = reg.save_person(res, {"document_country": "Uruguay", "gender": "Female"})
		self.assertEqual((said["needs_agreement"], said["difference"]), (1, 20.0))
		self.assertEqual(self.money(res), before)
		self.assertFalse(frappe.db.get_value("Guest", frappe.db.get_value("Reservation", res, "guest"), "uy_document_country"))
		self.assertNotIn("needs_agreement", reg.save_person(res, {"document_country": "Uruguay"}, agreed=20.0))
		self.assertAlmostEqual(self.money(res)[0][1] - before[0][1], 20.0)

	def test_an_issued_invoice_is_not_touched_and_it_is_said(self):
		res = self.without_country()
		before = self.money(res)
		with patch.object(reg, "_invoice_out", return_value=True):
			out = reg.save_person(res, {"document_country": "Uruguay"})
		self.assertEqual(out["invoice_kept"], 1)
		self.assertEqual(self.money(res), before)

	def test_a_companion_is_saved_on_their_row_and_the_desk_does_not_lose_it(self):
		res = self.house(occupants=[{"full_name": "Joana Souza da Silva", "nationality": "Brazilian", "age": 9}], adults=2)
		row = self.row(res, "Joana Souza da Silva")
		before = self.money(res)
		self.assertIn("names", self.listed()["Joana Souza da Silva"]["missing"])
		reg.save_person(res, {"first_names": "Joana", "last_names": "Souza da Silva", "gender": "Female", "birth": "2017-05-06",
		                      "document": "12.345.678-9", "document_type": "RG", "document_country": "Brazil",
		                      "residence": "Uruguay"}, row)
		self.assertEqual(self.money(res), before)
		update_occupants(res, [{"row": row, "full_name": "Joana Souza da Silva", "age": 9, "gender": "Female"}])
		file = self.lines(reg.download(PROP))
		self.assertEqual(next(x for x in file if x[5] == "Joana")[:11],
		                 ["123456789", "BR", "CI", "Souza", "da Silva", "Joana", "", "F", "BR", "UY", "06-05-2017"])
		# otra persona escrita encima de la fila no hereda nada
		update_occupants(res, [{"row": self.row(res, "Joana Souza da Silva"), "full_name": "Pablo Ruiz", "id_number": "77",
		                        "nationality": "Brazilian", "age": 40}])
		pablo = frappe.db.get_value("Stay Occupant", {"parent": res}, ["uy_last_names", "uy_residence_country", "date_of_birth"])
		self.assertEqual([x for x in pablo if x], [])
		self.assertIn("Pablo Ruiz", self.listed())

	def test_somebody_written_over_a_row_does_not_get_the_date_of_birth_of_who_was_there(self):
		res = self.house(occupants=[{**BRUNO, "date_of_birth": "1980-01-02"}])
		row = {"row": self.row(res, "Bruno Ferro"), "full_name": "Bruno Ferro", "id_number": "30111333"}
		# la tarjeta de registro devuelve lo que le contestó el servidor, con la fecha que ella no enseña
		sent = update_occupants(res, [row])["rows"][0]
		update_occupants(res, [{**sent, "full_name": "Carlos Gil", "id_number": "77666555"}])
		self.assertIsNone(frappe.db.get_value("Stay Occupant", {"parent": res}, "date_of_birth"))
		# y el hijo que se llama igual que el padre tampoco se lleva la suya
		sent = update_occupants(res, [{**sent, "row": self.row(res, "Carlos Gil"), "date_of_birth": "1980-01-02"}])["rows"][0]
		update_occupants(res, [sent, {"full_name": "Bruno Ferro", "id_number": "5"}])
		self.assertIsNone(frappe.db.get_value("Stay Occupant", {"parent": res, "id_number": "5"}, "date_of_birth"))

	def test_a_child_of_the_country_keeps_the_document_and_the_check_in_does_not_wait_for_it(self):
		from kamra.checkin import _ids

		res = self.house(occupants=[{"full_name": "Nina Paz", "nationality": "Uruguayan", "age": 6}], adults=1)
		doc = frappe.get_doc("Reservation", res)
		self.assertEqual(_ids(doc, frappe.get_doc("Guest", doc.guest))["missing"], [])
		update_occupants(res, [{"row": self.row(res, "Nina Paz"), "full_name": "Nina Paz", "age": 6, "id_type": "National ID",
		                        "id_number": "5.111.222-3", "date_of_birth": "2020-03-04"}])
		kept = frappe.db.get_value("Stay Occupant", {"parent": res}, ["id_number", "date_of_birth"])
		self.assertEqual([str(x) for x in kept], ["5.111.222-3", "2020-03-04"])
		self.assertTrue(self.listed()["Nina Paz"]["has_birth"])
