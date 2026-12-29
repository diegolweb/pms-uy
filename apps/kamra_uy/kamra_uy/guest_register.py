"""«Descargar CSV para el Ministerio del Interior» (86C; el fundador, 28-12): los huéspedes que entraron, listos para el Registro Informático de
Huéspedes y Pasajeros del Ministerio del Interior (decreto 390/013: cada huésped, en las 12 horas desde que entra).

Quién sale (`_people`): toda persona que ya entró (Checked In o Checked Out) —el titular, sus acompañantes y los niños— con
entrada en los últimos `DAYS` días (el portal no admite más), una vez por estadía. La línea la arma `pure.guest_register`.

Qué queda guardado: `UY Guest Register File` (quién descargó y cuándo, y qué contestó el portal) y, por persona, `UY Guest
Register Entry` (su línea, su entrada y la salida que se mandó). El archivo no se guarda: se hace al pedirlo.

Los estados de una persona: por registrar → descargada, sin contestar («Downloaded») → registrada («Registered»: el portal
aceptó el archivo, o recepción dijo que ya estaba). «Dio error» la devuelve a la lista («Returned», conserva su número de
línea). El portal rechaza el archivo ENTERO si alguien se repite: `active_key` es única mientras la línea vale, y descargar
espera su turno en el hotel.

Una persona registrada se reconoce en su estadía por lo más seguro que quede (`_rank`): su fila, su documento (una huella, no
el número) y su nombre; con OTRO número ya no es ella (`_another`), y vuelve a la lista. La fila sola no basta:
kamra.api.update_occupants borra y rehace las de los acompañantes cada vez que se guarda la lista. La línea recuerda también
quiénes eran los demás (`others`): ninguno de ellos puede quedarse con ella.

Lo que está en el portal es un documento: una línea que lo lleva es de quien lo tenga, aunque esté en otra habitación (`_assign`).
En un grupo con un solo titular, la línea de «Pablo, 114» es de Pablo cuando en la 114 se escribe quién está de verdad. Y si
su reserva se canceló y tiene otra con la misma entrada, sigue en el portal.

El dinero no se mueve desde aquí. El IVA sale del documento del titular: lo que ya está puesto solo se lee, y se rellena lo
que falta (`_fill_document`); si eso cambia el total, antes de guardar se dice con el importe, y con la factura emitida no se
toca. La residencia del titular se escribe sin eventos: aquí es un dato para el portal (D-HR-74).
"""

from __future__ import annotations

import hashlib
import hmac
from collections import defaultdict
from datetime import timedelta

import frappe
from frappe import _
from frappe.utils import add_days, cint, flt, get_datetime, getdate, now_datetime, nowdate
from kamra.authz import require_perm
from kamra.lost_race import asked_property, property_of, retry_lost_race, stay_property
from kamra.reads import reads_only

from kamra_uy.fiscal import connector, model
from kamra_uy.pure import guest_register as rihp

FILE = "UY Guest Register File"
ENTRY = "UY Guest Register Entry"
BIRTH_REQUIRED = "uy_register_birth_required"  # Property: nace encendido, el portal exige la fecha (88F)
NAMES_OK = "uy_last_names"  # Guest: los apellidos que confirmó recepción; si el apellido cambia después, deja de valer

DAYS = 60
ADULT = 18
# en `others`, con las huellas de los demás y las de cómo acaba el número de esta (`_tails`): había otra persona con el mismo
# nombre y el mismo documento, o los dos sin él
TWIN = "="
HOURS = 12
IN = ("Checked In", "Checked Out")
DOWNLOADED, REGISTERED, RETURNED = "Downloaded", "Registered", "Returned"
ACCEPTED, REJECTED = "Accepted", "Rejected"
BY_FILE, BY_HAND, NOBODY = "File", "By hand", "Nobody else"
ACTIVE = (DOWNLOADED, REGISTERED)
GENDERS = tuple(rihp.SEXES)
_SAVEPOINT = "uy_guest_register"
AGENT = "Kamra Agent"  # la cuenta del conserje de IA: fuera, aunque tenga los permisos de recepción


# ── quién ────────────────────────────────────────────────────────────────────────────────────────────────────────
def _mark(number) -> str:
	"""La huella del documento: dice si es el mismo sin guardar el número."""
	number = rihp.document_number(number).casefold()
	if not number:
		return ""
	from frappe.utils.password import get_encryption_key

	return hmac.new(get_encryption_key().encode(), number.encode(), hashlib.sha256).hexdigest()[:32]


def _same_name(a, b) -> bool:
	return bool(a) and rihp.clean(a).casefold() == rihp.clean(b).casefold()


def _alike(a, b) -> bool:
	"""El mismo nombre escrito de otra forma: «Ana Ferro» y «Ferro Ana María»."""
	a, b = (set(rihp.clean(x).casefold().split()) for x in (a, b))
	return bool(a and b) and (a <= b or b <= a)


def _who(p: dict) -> str:
	"""Una persona por todo lo apuntado, su nombre y su documento, en una huella."""
	return _mark(f"{p['name']} {p['mark']}")


def _fits(hidden: str, number) -> bool:
	"""Si un número tapado a la salida («•••••3456») puede ser ese: acaba igual y no es más largo."""
	number, tail = rihp.document_number(number).casefold(), rihp.document_number(hidden.lstrip("•")).casefold()
	return bool(number and tail) and number.endswith(tail) and len(number) <= len(hidden)


def _tails(number) -> set[str]:
	"""Las huellas de cómo acaba el documento: lo único que queda de él cuando se tapa a la salida."""
	number = rihp.document_number(number)
	return {f"~{_mark(number[-n:])}" for n in (2, 3, 4) if len(number) >= n}


def _corrected(mark: str, number) -> bool:
	"""Si `mark` es la huella de ese número con una letra mal: una cambiada, de más, de menos o dos vecinas cruzadas."""
	number, signs = rihp.document_number(number).casefold(), "0123456789abcdefghijklmnopqrstuvwxyz"
	cuts = [(number[:i], number[i:]) for i in range(len(number) + 1)]
	return any(_mark(near) == mark for a, b in cuts for near in (
		a + b[1:], *(a + c + b for c in signs), *(a + c + b[1:] for c in signs if b), a + b[1:2] + b[:1] + b[2:]))


def _another(e, p: dict) -> bool:
	"""Si la persona lleva ya OTRO número que el de su línea: quien está en el portal no es ella. Corregir una letra no la
	cambia; una ficha nueva, sí."""
	if not e.mark or e.mark == p["mark"]:
		return False
	others = (e.others or "").split()
	if p["mark"]:
		return p["mark"] not in others and not ((p["row"] or p["guest"] == e.row) and _corrected(e.mark, p["document"]))
	tails = {x for x in others if x.startswith("~")}
	return bool(p["hidden"] and tails) and f"~{_mark(p['hidden'].lstrip('•'))}" not in tails


def _document(number, stay) -> dict:
	"""El documento, y el número tapado cuando ya no se sabe cuál era."""
	full = connector._full_number(number, stay.name, stay.get("invoices"))
	return {"document": full, "hidden": number if not full and "•" in (number or "") else ""}


class _Countries:
	"""Los países de Kamra por su nombre y las nacionalidades, preguntados una vez cada uno."""

	def __init__(self):
		self.codes = {c.name: (c.code or "").upper() for c in frappe.get_all("Country", fields=["name", "code"])}
		self.said = {}

	def iso(self, name) -> str | None:
		return self.codes.get(name) or None

	def nationality(self, value) -> str | None:
		if value not in self.said:
			self.said[value] = connector._nationality(value)
		return self.said[value]


def _stays(property: str, since, reservation: str | None = None) -> list:
	stay = frappe.qb.DocType("Reservation")
	other = frappe.qb.DocType("Stay Occupant")
	room = frappe.qb.DocType("Room")
	came = frappe.qb.from_(other).select(other.parent).where(
		(other.parenttype == "Reservation") & (other.arrived_at >= since))
	query = (frappe.qb.from_(stay).left_join(room).on(room.name == stay.room)
	         .select(stay.name, stay.status, stay.guest, stay.guest_name, stay.actual_check_in, stay.actual_check_out,
	                 stay.check_in_date, stay.check_out_date, stay.adults, stay.children, stay.infants,
	                 stay.over_capacity_guests, stay.room_type, stay.uy_declared_residence, room.room_number)
	         .where((stay.property == property) & stay.status.isin(IN)))
	if reservation:
		query = query.where(stay.name == reservation)
	else:
		query = query.where((stay.actual_check_in >= since) | (stay.check_in_date >= since) | stay.name.isin(came))
	return query.run(as_dict=True)


def _size(stay) -> int:
	"""Cuántas personas son, como en «Total de Personas Alojadas» (kamra.house_people)."""
	from kamra.house_people import _party

	return sum(_party(stay).values())


def _names(first, last, full, confirmed: bool) -> dict:
	"""Nombres y apellidos: los que confirmó recepción, los únicos posibles (dos palabras) o los que se proponen."""
	if confirmed:
		return {"first_names": rihp.clean(first), "last_names": rihp.clean(last), "names_ok": True, "confirmed": True}
	if rihp.words(full) == 2 and rihp.clean(first) and rihp.clean(last):
		return {"first_names": rihp.clean(first), "last_names": rihp.clean(last), "names_ok": True}
	first, last = rihp.propose(full)
	return {"first_names": first, "last_names": last, "names_ok": not rihp.doubtful(full)}


def _main(stay, guest, c: _Countries) -> dict:
	guest = guest or frappe._dict()
	nationality = c.nationality(guest.nationality)
	country = model.document_country(guest.id_type, c.iso(guest.uy_document_country), nationality, stay.uy_declared_residence)
	full = guest.full_name or stay.guest_name
	lived = c.iso(guest.residence_country)
	return {"row": None, "guest": stay.guest, "name": rihp.clean(full), "gender": guest.gender, "birth": guest.date_of_birth,
	        **_names(guest.first_name, guest.last_name, full, bool(guest.last_name and guest.get(NAMES_OK) == guest.last_name)),
	        **_document(guest.id_number, stay), "document_type": guest.id_type,
	        "document_country": country, "nationality": nationality, "residence": lived or country,
	        "residence_proposed": not lived and bool(country), "arrived": _entered(stay), "left": None}


def _companion(stay, o, c: _Countries) -> dict:
	nationality = c.nationality(o.nationality)
	country = (c.iso(o.uy_document_country) or nationality or model.document_country(o.id_type, None))
	lived = c.iso(o.uy_residence_country)
	entered, arrived = _entered(stay), get_datetime(o.arrived_at) if o.arrived_at else None
	confirmed = bool(o.uy_first_names and o.uy_last_names) and _same_name(f"{o.uy_first_names} {o.uy_last_names}", o.full_name)
	return {"row": o.name, "guest": None, "name": rihp.clean(o.full_name), "gender": o.gender, "birth": o.date_of_birth,
	        **_names(o.uy_first_names, o.uy_last_names, o.full_name, confirmed),
	        **_document(o.id_number, stay), "document_type": o.id_type,
	        "document_country": country, "nationality": nationality, "residence": lived or country,
	        "residence_proposed": not lived and bool(country),
	        "arrived": max(entered, arrived) if arrived else entered, "left": o.left_at}


def _entered(stay):
	return get_datetime(stay.actual_check_in or stay.check_in_date)


def _leaves(stay, person) -> str | None:
	"""El día en que se va: el de verdad si ya se fue, y si no, el previsto."""
	day = person["left"] or (stay.actual_check_out if stay.status == "Checked Out" else None) or stay.check_out_date
	day = getdate(day) if day else None
	return str(day) if day and day >= getdate(person["arrived"]) else None


def _party_of(stay, guest, occupants, c: _Countries) -> tuple[list[dict], int]:
	"""Las personas de una estadía, el titular primero, y cuántas faltan por apuntar. El titular apuntado además entre los
	acompañantes es una sola persona: el mismo nombre, y no otro documento. Quien se llama igual con otro documento, o lleva el
	suyo con otro nombre, es otra persona, y se ve. También si la edad, la fecha de nacimiento o el sexo dicen que es otro."""
	main = _main(stay, guest, c)
	main.update(mark=_mark(main["document"]), place=0)
	people, size, extra = [main], _size(stay), len(occupants)
	for place, o in enumerate(occupants, 1):
		person = _companion(stay, o, c)
		person.update(mark=_mark(person["document"]), place=place)
		if person["mark"] and main["mark"]:
			again = person["mark"] == main["mark"] and _alike(person["name"], main["name"])
		else:
			again = (1 + extra > size and _same_name(person["name"], main["name"])
			         and not (person["gender"] and main["gender"] and person["gender"] != main["gender"]))
		if again and not _other_age(main, person, o.age):
			extra -= 1
			continue
		people.append(person)
	for p in people:
		p.update(reservation=stay.name, room=stay.room_number or "", check_in=str(getdate(p["arrived"])),
		         check_out=_leaves(stay, p), in_house=stay.status == "Checked In", party=people)
	return people, max(0, size - 1 - extra)


def _unnamed(lacking: int, size: int, said: list[int]) -> int:
	"""Cuántas faltan por apuntar. «No vino nadie más» vale hasta las personas que eran entonces: si después son más, avisa."""
	return max(0, min([lacking, *(size - n for n in said)]))


def _other_age(main: dict, person: dict, age) -> bool:
	"""Si la fecha de nacimiento o la edad dicen que no es el titular. La edad se escribe a ojo: un año arriba o abajo es la misma."""
	if person["birth"] and main["birth"]:
		return getdate(person["birth"]) != getdate(main["birth"])
	came = getdate(main["arrived"])

	def years(birth) -> int:
		birth = getdate(birth)
		return came.year - birth.year - ((came.month, came.day) < (birth.month, birth.day))

	age = years(person["birth"]) if person["birth"] else cint(age)
	if main["birth"]:
		return bool(age) and abs(age - years(main["birth"])) > 1
	return 0 < age < ADULT


def _rank(e, p: dict, kept: bool = False) -> int | None:
	"""Cuánto se parece la línea `e` a esa persona: 0, lo más seguro; None, no es suya. `kept`: aunque lleve otro número."""
	name, document = _same_name(e.person_name, p["name"]), bool(e.mark) and e.mark == p["mark"]
	if not (name or document) or (not kept and _another(e, p)):
		return None
	if e.row and e.row == (p["row"] or p["guest"]):
		return 0
	others = (e.others or "").split()
	if _who(p) in others or (p["mark"] in others and not name):
		return None  # ya estaba cuando se hizo la línea, y era de otro
	if document or p["mark"] in others:  # su nombre con el documento de otro de entonces: estaban cruzados
		return 1 if name else 2
	# solo el nombre: antes quien ya estaba al hacerse la línea y no lleva otro documento; luego, quien sigue como estaba y el
	# mismo papel (si entonces había dos iguales, al revés: solo el papel los distingue)
	changed, moved = bool(e.mark) != bool(p["mark"]), bool(e.main) != (not p["row"])
	late = bool(e.creation) and p["arrived"] > get_datetime(e.creation)
	return 3 + 8 * late + 4 * bool(e.mark and p["mark"]) + (changed + 2 * moved if TWIN in others else 2 * changed + moved)


def _match(entries: list, people: list[dict], to: str = "entry") -> None:
	"""Pone en cada persona (`entry`) la línea que ya es suya: cada una, a quien mejor encaja (si dos encajan igual,
	al que está en el mismo puesto de la lista), y de una sola persona. Si quien encajaba lleva ya otro número, la línea no es
	de nadie, salvo que alguien tenga el suyo; si ese ya tiene la suya, le sobra (`spare`)."""
	pairs, void = [], set()
	for i, e in enumerate(entries):
		for j, p in enumerate(people) if e.source != NOBODY else ():
			rank = _rank(e, p, kept=True)
			if rank is not None and _another(e, p):
				rank = 2.5  # detrás de quien lleva el documento, delante de quien solo se llama igual
				void.add((i, j))
			if rank is not None:
				pairs.append((rank, e.place != p["place"], i, j))
	given = set()
	for _best, _moved, i, j in sorted(pairs):
		if i in given:
			continue
		if (i, j) in void:
			given.add(i)
			held = [p for p in people if p.get(to) and p["mark"] == entries[i].mark]
			if held:
				min(held, key=lambda p: not _same_name(entries[i].person_name, p["name"])).setdefault("spare", []).append(entries[i])
		elif not people[j].get(to):
			given.add(i)
			people[j][to] = entries[i]
	for p in people:
		p.setdefault(to, None)


def _together(a, b) -> bool:
	"""Si dos (personas o líneas) coinciden alguna noche: con el mismo documento son la misma persona."""
	def nights(x):
		first = getdate(x["check_in"])
		return first, max(getdate(x["check_out"] or first), first + timedelta(days=1))

	(a_in, a_out), (b_in, b_out) = nights(a), nights(b)
	return a_in < b_out and b_in < a_out


def _coming(property: str, lines: list, names: list | None = None) -> list[dict]:
	"""Quienes todavía no entraron, de las reservas que coinciden en fechas con esas líneas o personas (`names`: solo a nombre
	de esos titulares)."""
	from kamra.guest_documents import _LIVE

	stays = frappe.get_all("Reservation", filters={
		"property": property, "status": ["in", [s for s in _LIVE if s not in IN]],
		"check_in_date": ["<=", max(getdate(e["check_out"] or e["check_in"]) for e in lines)],
		"check_out_date": [">=", min(getdate(e["check_in"]) for e in lines)],
		**({"guest_name": ["in", names]} if names else {})},
		fields=["name", "guest", "guest_name", "check_in_date as check_in", "check_out_date as check_out"])
	numbers = dict(frappe.get_all("Guest", filters={"name": ["in", [s.guest for s in stays if s.guest] or [""]]},
	                              fields=["name", "id_number"], as_list=True))
	listed = defaultdict(list)
	for o in frappe.get_all("Stay Occupant", filters={"parenttype": "Reservation", "parent": ["in", [s.name for s in stays] or [""]]},
	                        fields=["parent", "id_number"]):
		listed[o.parent].append(o.id_number)
	invoices = _invoices((s.name, [numbers.get(s.guest), *listed[s.name]]) for s in stays)
	return [{"mark": _mark(full), "document": full, "check_in": s.check_in, "check_out": s.check_out,
	         "row": n or None, "guest": s.guest, "name": "" if n else rihp.clean(s.guest_name)}
	        for s in stays for n, number in enumerate((numbers.get(s.guest), *listed[s.name]))
	        for full in [connector._full_number(number, s.name, invoices.get(s.name, []))]]


def _invoices(numbers) -> dict[str, list]:
	"""Las facturas de las reservas con algún número tapado (el entero sale de ellas), en una consulta. `numbers`: (reserva,
	sus números)."""
	hidden = [name for name, said in numbers if any("•" in (n or "") for n in said)]
	return connector._invoiced_each(hidden, "request_json") if hidden else {}


def _elsewhere(e, party: list[dict], bearers: list[dict]) -> list[dict]:
	"""De `bearers`, quienes llevan el documento de la línea sin ser alguien de su estadía con el número ya tapado: quien se
	fue antes de lo previsto y volvió con otra ficha es la misma persona, y su estadía nueva no está en el portal."""
	same = [p for p in party if p["hidden"] and _rank(e, p) is not None]
	return [b for b in bearers if _together(e, b)
	        and not any(_fits(p["hidden"], b["document"]) and not _together(p, b) for p in same)]


def _assign(property: str, entries: dict, parties: dict, to: str = "entry", undone: list | tuple = ()) -> None:
	"""Las líneas de cada estadía, a sus personas (`_match`). Si en ella ya nadie lleva el documento de una línea y en otra que
	coincide en fechas sí, la línea es de esa persona; si ya tiene la suya, esta le sobra (`spare`). Quien quedó en la primera no
	está en el portal, salvo que recepción marcara a mano las dos habitaciones: eran dos personas, y cada una sigue (`kept`).
	Con el número ya tapado, quien tiene la ficha de la línea. `undone`: las de reservas canceladas, para quien tiene otra con
	la misma entrada."""
	bearers, hidden, away = defaultdict(list), defaultdict(list), []
	for party in parties.values():
		for p in party:
			if p["mark"]:
				bearers[p["mark"]].append(p)
			elif p["hidden"] and not p["row"]:
				hidden[p["guest"]].append(p)
	for reservation, lines in entries.items():
		here = {p["mark"] for p in parties.get(reservation, ())}
		away += [e for e in lines if e.source != NOBODY and e.mark and e.mark not in here]
	there = {}
	for e in away:
		party = parties.get(e.reservation, ())
		there[e.name] = _elsewhere(e, party, bearers[e.mark])
		if not there[e.name] and e.main and not any(p["guest"] == e.row for p in party):
			there[e.name] = [p for p in hidden[e.row] if _together(e, p) and _alike(e.person_name, p["name"])]
	unseen = [e for e in away if not there[e.name]]
	coming = defaultdict(list)
	for c in _coming(property, unseen) if unseen else ():
		coming[c["mark"]].append(c)
	gone = {e.name for e in away if there[e.name] or _elsewhere(e, parties.get(e.reservation, ()), coming[e.mark])}
	for reservation, party in parties.items():
		_match([e for e in entries.get(reservation, ()) if e.name not in gone], party, to)
	for e in undone:
		there[e.name] = [p for p in bearers[e.mark] if p["check_in"] == str(e.check_in) and _alike(e.person_name, p["name"])]
	for e in [*undone, *away]:
		if not there[e.name]:
			continue
		best = min(there[e.name], key=lambda p: (not p[to], p["check_in"] != str(e.check_in), (p["row"] or p["guest"]) != e.row,
		                                         not _same_name(e.person_name, p["name"])))
		if not best[to]:
			best[to] = e
			continue
		main = next((p for p in parties.get(e.reservation, ()) if not p["row"]), None)
		if (e.source == BY_HAND and e.main and best[to].reservation == best["reservation"] and main and not main[to]
		        and _rank(e, main, kept=True) is not None):
			main.update({to: e, "kept": True})
		else:
			best.setdefault("spare", []).append(e)


_KNOWN = ("name", "reservation", "main", "row", "place", "others", "mark", "person_name", "source", "line_no",
          "creation", "check_in", "check_out")  # lo que mira `_match`
_LINE = (*_KNOWN, "file", "status", "answered_on", "answered_by")


def _undone(property: str, since) -> list:
	"""Las líneas que valen de reservas canceladas: a alguien se le deshizo el check-in y puede tener otra reserva."""
	entry, stay = frappe.qb.DocType(ENTRY), frappe.qb.DocType("Reservation")
	return (frappe.qb.from_(entry).join(stay).on(stay.name == entry.reservation)
	        .select(*(entry[f] for f in _LINE))
	        .where((entry.property == property) & entry.status.isin(ACTIVE) & (entry.check_in >= since) & (entry.mark != "")
	               & stay.status.isin(("Cancelled", "No Show")))
	        .orderby(entry.creation)).run(as_dict=True)


def _people(property: str, reservation: str | None = None) -> dict:
	"""Las personas que entraron, cada una con su línea si la tiene (`entry`) y lo que le falta (`missing`), y las
	estadías a las que les falta apuntar a alguien (`nameless`) o se dijo que no vino nadie más (`nobody`)."""
	if frappe.session.user != "Administrator" and AGENT in frappe.get_roles():
		frappe.throw(_("Esta cuenta no puede ver el registro de huéspedes."), frappe.PermissionError)
	floor = getdate(add_days(nowdate(), -DAYS))
	stays = _stays(property, floor, reservation)
	names = [s.name for s in stays] or [""]
	c = _Countries()
	guests = {g.name: g for g in frappe.get_all(
		"Guest", filters={"name": ["in", [s.guest for s in stays if s.guest] or [""]]},
		fields=["name", "first_name", "last_name", "full_name", "gender", "date_of_birth", "id_type", "id_number",
		        "nationality", "residence_country", "uy_document_country", NAMES_OK])}
	types = {t.name: t for t in frappe.get_all(
		"Room Type", filters={"property": property},
		fields=["name", "adults_capacity", "children_capacity", "max_total_occupants", "free_child_age", "child_age_limit"])}
	occupants, entries = defaultdict(list), defaultdict(list)
	for o in frappe.get_all(
			"Stay Occupant", filters={"parenttype": "Reservation", "parent": ["in", names]}, order_by="idx asc",
			fields=["name", "parent", "full_name", "gender", "nationality", "id_type", "id_number", "arrived_at", "left_at",
			        "age", "date_of_birth", "uy_first_names", "uy_last_names", "uy_document_country", "uy_residence_country"]):
		occupants[o.parent].append(o)
	for e in frappe.get_all(ENTRY, filters={"reservation": ["in", names], "status": ["in", ACTIVE]}, order_by="creation asc",
	                        fields=list(_LINE)):
		entries[e.reservation].append(e)
	need_birth = cint(frappe.db.get_value("Property", property, BIRTH_REQUIRED))
	invoices = _invoices((s.name, [(guests.get(s.guest) or {}).get("id_number"), *(o.id_number for o in occupants[s.name])])
	                     for s in stays)
	now, people, nameless, nobody, sizes = now_datetime(), [], [], [], {}
	parties, lack = {}, {}
	stays.sort(key=lambda s: (not s.room_number, str(s.room_number or "").zfill(12), str(_entered(s)), s.name))
	for s in stays:
		s.update({k: v for k, v in (types.get(s.room_type) or {}).items() if k != "name"}, invoices=invoices.get(s.name, []))
		parties[s.name], lack[s.name] = _party_of(s, guests.get(s.guest), occupants[s.name], c)
	_assign(property, entries, parties, undone=_undone(property, floor))
	for s in stays:
		for p in parties[s.name]:
			if p["arrived"] > now or getdate(p["check_in"]) < floor:
				continue
			p["overdue"] = now - p["arrived"] > timedelta(hours=HOURS)
			people.append(p)
		said = [e for e in entries[s.name] if e.source == NOBODY]
		nobody += [{"entry": e, "reservation": s.name, "room": s.room_number or "", "guest_name": s.guest_name,
		            "check_in": str(getdate(_entered(s)))} for e in said]
		sizes[s.name] = _size(s)
		lacking = _unnamed(lack[s.name], sizes[s.name], [e.line_no for e in said])
		if lacking > 0 and getdate(_entered(s)) >= floor:
			nameless.append({"reservation": s.name, "room": s.room_number or "", "guest_name": s.guest_name, "count": lacking,
			                 "check_in": str(getdate(_entered(s))),
			                 "overdue": now - _entered(s) > timedelta(hours=HOURS)})
	_borrowed_names(property, people)
	for p in people:
		p["missing"] = rihp.missing(p, bool(need_birth))
	_repeated(people)
	return {"people": people, "nameless": nameless, "nobody": nobody, "need_birth": bool(need_birth), "sizes": sizes, "parties": parties}


def _repeated(people: list[dict]) -> None:
	"""El mismo documento en dos habitaciones las mismas noches: va una vez, o el portal rechazaría el archivo."""
	taken = defaultdict(list)
	for p in people:
		p["same_as"] = None
		if p["entry"] and p["mark"]:
			taken[p["mark"]].append(p)
	for p in people:
		if p["entry"] or not p["mark"]:
			continue
		other = next((o for o in taken[p["mark"]] if _together(o, p)), None)
		if other:
			p["same_as"] = {"name": other["name"], "room": other["room"]}
		else:
			taken[p["mark"]].append(p)


def _borrowed_names(property: str, people: list[dict]) -> None:
	"""Dos titulares de estadías distintas con el mismo nombre y no el mismo documento: casi siempre es el nombre de quien
	reservó, copiado en la otra habitación, haya entrado o no. Se pregunta a quien ya tiene documento, salvo que recepción lo
	confirmara o que ya esté en el portal o en un archivo."""
	ask = [p for p in people if not p["row"] and p["name"] and p["mark"] and not p.get("confirmed") and not p["entry"]]
	if not ask:
		return
	same = defaultdict(list)
	for p in [*people, *_coming(property, ask, sorted({p["name"] for p in ask}))]:
		if not p["row"]:
			same[p["name"].casefold()].append(p)
	for p in ask:
		if any(o["mark"] != p["mark"] and o["guest"] != p["guest"] and (o["mark"] or _together(o, p))
		       for o in same[p["name"].casefold()]):
			p["names_ok"] = False


def _ready(p: dict) -> bool:
	return not (p["entry"] or p["missing"] or p["same_as"])


# ── la pantalla ──────────────────────────────────────────────────────────────────────────────────────────────────
def _assert_uruguay(property: str) -> None:
	if not isinstance(property, str) or not connector.is_uruguay(property):
		frappe.throw(_("Este registro es solo para hoteles de Uruguay."))


@frappe.whitelist(methods=["POST"])
@require_perm("Guest", "handle_guests")
@reads_only
def pending(property: str) -> dict:
	"""Cuántas personas faltan por registrar en el portal: también lo descargado que nadie contestó."""
	_assert_uruguay(property)
	found = _people(property)
	return {"count": sum(1 for p in found["people"] if not p["entry"] or p["entry"].status == DOWNLOADED)
	        + sum(n["count"] for n in found["nameless"])}


def _shown(p: dict) -> dict:
	keep = ("reservation", "row", "guest", "name", "first_names", "last_names", "room", "check_in", "check_out", "in_house",
	        "gender", "residence", "residence_proposed", "missing", "overdue", "same_as")
	return {**{k: p[k] for k in keep}, "has_birth": bool(p["birth"]), "ready": _ready(p),
	        "unknown_countries": rihp.unknown_countries(p), "error_line": p["failed"].line_no if p.get("failed") else None}


def _full_names(users) -> dict:
	users = {u for u in users if u}
	return {u.name: u.full_name or u.name for u in frappe.get_all(
		"User", filters={"name": ["in", list(users) or [""]]}, fields=["name", "full_name"])}


def _state(property: str) -> dict:
	found = _people(property)
	waiting = frappe.get_all(FILE, filters={"property": property, "status": DOWNLOADED}, order_by="creation desc",
	                         fields=["name", "creation", "owner"])
	last = frappe.get_all(FILE, filters={"property": property}, order_by="creation desc", limit=1, fields=["name", "status"])
	if last and last[0].status == REJECTED:
		failed = defaultdict(list)
		for e in frappe.get_all(ENTRY, filters={"file": last[0].name}, order_by="line_no asc", fields=list(_KNOWN)):
			failed[e.reservation].append(e)
		_assign(property, failed, found["parties"], "failed")
	done = [p for p in found["people"] if p["entry"] and p["entry"].status == REGISTERED]
	people = _full_names([f.owner for f in waiting] + [p["entry"].answered_by for p in done]
	                    + [n["entry"].answered_by for n in found["nobody"]])
	rows = {p["entry"].name: p for p in found["people"] if p["entry"]}
	files = []
	for f in waiting:
		sent = frappe.get_all(ENTRY, filters={"file": f.name}, order_by="line_no asc",
		                      fields=["name", "reservation", "person_name", "line_no"])
		files.append({"name": f.name, "at": str(f.creation)[:19], "by": people.get(f.owner, f.owner), "people": [
			{"line": e.line_no, "reservation": e.reservation, "name": e.person_name,
			 "room": rows[e.name]["room"] if e.name in rows else ""} for e in sent]})
	return {
		"people": [_shown(p) for p in found["people"] if not p["entry"]],
		"nameless": found["nameless"],
		"files": files,
		"registered": [{"entry": p["entry"].name, "reservation": p["reservation"], "row": p["row"], "name": p["name"], "room": p["room"],
		                "check_in": p["check_in"], "by_hand": p["entry"].source == BY_HAND,
		                "at": str(p["entry"].answered_on or "")[:19],
		                "by": people.get(p["entry"].answered_by, p["entry"].answered_by)}
		               for p in sorted(done, key=lambda p: str(p["entry"].answered_on or ""), reverse=True)]
		# un toque equivocado también se deshace
		+ [{"entry": n["entry"].name, "reservation": n["reservation"], "row": NOBODY, "room": n["room"], "check_in": n["check_in"],
		    "name": _("{0}: no vino nadie más").format(n["guest_name"]), "by_hand": True,
		    "at": str(n["entry"].answered_on or "")[:19], "by": people.get(n["entry"].answered_by, n["entry"].answered_by)}
		   for n in found["nobody"]],
		"changes": [{"entry": p["entry"].name, "reservation": p["reservation"], "name": p["name"], "room": p["room"],
		             "was": str(p["entry"].check_out), "now": p["check_out"]}
		            for p in done if p["entry"].check_out and p["check_out"] and str(p["entry"].check_out) != p["check_out"]],
		"ever_downloaded": bool(last), "need_birth": found["need_birth"],
	}


@frappe.whitelist(methods=["POST"])
@require_perm("Guest", "handle_guests")
@reads_only
def state(property: str) -> dict:
	"""La pantalla entera: por registrar, sin apuntar, archivos sin contestar, registrados y salidas que cambiaron."""
	_assert_uruguay(property)
	return _state(property)


# ── descargar y contestar ────────────────────────────────────────────────────────────────────────────────────────
def _entry(p: dict, **values) -> None:
	who = p["mark"] or p["name"].casefold()
	if values["source"] == BY_HAND:  # a mano van también dos con el mismo nombre, o con el mismo documento
		who += f"|{p['row']}"
	key = hashlib.sha256(f"{p['reservation']}|{who}".encode()).hexdigest()[:40]
	while frappe.db.exists(ENTRY, {"active_key": key}):  # la tiene la línea de otra persona: esta no tenía ninguna
		key = hashlib.sha256(key.encode()).hexdigest()[:40]
	mine, rest = {p["mark"], _who(p)}, [o for o in p["party"] if o is not p]
	others = {x for o in rest for x in (o["mark"], _who(o)) if x} - mine
	if any(_who(o) in mine for o in rest):
		others.add(TWIN)
	others |= _tails(p["document"])
	frappe.get_doc({"doctype": ENTRY, "reservation": p["reservation"], "main": int(not p["row"]), "person_name": p["name"][:140],
	                "mark": p["mark"], "row": p["row"] or p["guest"], "place": p["place"], "others": " ".join(sorted(others)),
	                "active_key": key, "check_in": p["check_in"], "check_out": p["check_out"],
	                **values}).insert(ignore_permissions=True)


def _csv(name: str, people: list[dict]) -> dict:
	return {"file": name, "filename": f"ministerio-del-interior-{now_datetime():%Y-%m-%d-%H%M}.csv", "content": rihp.content(people)}


@frappe.whitelist(methods=["POST"])
@require_perm("Guest", "handle_guests")
@retry_lost_race(turn=asked_property)
def download(property: str) -> dict:
	"""El archivo con las personas que están listas. Queda esperando a que recepción diga qué contestó el portal."""
	_assert_uruguay(property)
	people = [p for p in _people(property)["people"] if _ready(p)]
	if not people:
		frappe.throw(_("No hay nadie listo para descargar. Recargue la página."))
	doc = frappe.get_doc({"doctype": FILE, "property": property, "status": DOWNLOADED, "people": len(people)})
	doc.insert(ignore_permissions=True)
	for n, p in enumerate(people, 1):
		_entry(p, property=property, file=doc.name, line_no=n, status=DOWNLOADED, source=BY_FILE)
	return _csv(doc.name, people)


@frappe.whitelist(methods=["POST"])
@require_perm("Guest", "handle_guests", scope={"file": FILE})
@retry_lost_race(turn=property_of(FILE, "file"))
def download_again(file: str) -> dict:
	"""El mismo archivo, con las mismas líneas, mientras nadie haya dicho qué contestó el portal."""
	doc = _file(file)
	if doc.status != DOWNLOADED:
		frappe.throw(_("Este archivo ya tiene respuesta. Recargue la página."))
	mine = {p["entry"].name: p for p in _people(doc.property)["people"] if p["entry"] and p["entry"].file == file}
	sent = frappe.get_all(ENTRY, filters={"file": file}, order_by="line_no asc", fields=["name", "person_name"])
	for e in sent:
		if e.name not in mine or mine[e.name]["missing"]:
			frappe.throw(_("Los datos de {0} cambiaron desde la descarga. Toque «Dio error» y descargue otra vez.")
			             .format(e.person_name))
		frappe.db.set_value(ENTRY, e.name, "check_out", mine[e.name]["check_out"])
	return _csv(file, [mine[e.name] for e in sent])


def _file(file: str):
	name = frappe.db.get_value(FILE, file, "name", for_update=True) if isinstance(file, str) else None
	if not name:
		frappe.throw(_("No se encontró el archivo."))
	return frappe.get_doc(FILE, name)


@frappe.whitelist(methods=["POST"])
@require_perm("Guest", "handle_guests", scope={"file": FILE})
@retry_lost_race(turn=property_of(FILE, "file"))
def answer(file: str, accepted: int) -> dict:
	"""Qué contestó el portal: lo aceptó (sus personas quedan registradas) o dio error (vuelven a la lista)."""
	doc = _file(file)
	if doc.status == DOWNLOADED:
		ok = bool(cint(accepted))
		doc.update({"status": ACCEPTED if ok else REJECTED, "answered_on": now_datetime(), "answered_by": frappe.session.user})
		doc.save(ignore_permissions=True)
		for name in frappe.get_all(ENTRY, filters={"file": file, "status": DOWNLOADED}, pluck="name"):
			_answer_entry(name, REGISTERED if ok else RETURNED)
	return _state(doc.property)


def _hand_over(entry: str, mark: str | None, row: str, name: str) -> None:
	"""La línea, con el documento y el nombre de quien la tiene."""
	frappe.db.set_value(ENTRY, entry, {"mark": mark or None, "row": row, "person_name": name[:140]}, update_modified=False)


def _answer_entry(name: str, status: str) -> None:
	values = {"status": status, "answered_on": now_datetime(), "answered_by": frappe.session.user}
	if status == RETURNED:
		values["active_key"] = None
	frappe.db.set_value(ENTRY, name, values)


@frappe.whitelist(methods=["POST"])
@require_perm("Guest", "handle_guests")
@retry_lost_race(turn=asked_property)
def already_registered(property: str, people) -> dict:
	"""«Ya está en el portal»: recepción las registró a mano. `people`: [{reservation, row}] (row vacío, el titular). No
	pide ningún dato que les falte."""
	_assert_uruguay(property)
	wanted = {(p.get("reservation"), p.get("row") or None) for p in frappe.parse_json(people) or []}
	found = {(p["reservation"], p["row"]): p for p in _people(property)["people"]}
	if not wanted or wanted - set(found):
		frappe.throw(_("La lista cambió desde que la abrió. Recargue la página."))
	for key in wanted:
		if not found[key]["entry"]:
			_entry(found[key], property=property, status=REGISTERED, source=BY_HAND, answered_on=now_datetime(),
			       answered_by=frappe.session.user)
	return _state(property)


@frappe.whitelist(methods=["POST"])
@require_perm("Guest", "handle_guests")
@retry_lost_race(turn=asked_property)
def back_to_list(property: str, entries) -> dict:
	"""Deshace un «Ya está en el portal» o un «El portal lo aceptó» de esas personas: vuelven a la lista."""
	_assert_uruguay(property)
	names = [str(n) for n in frappe.parse_json(entries) or []]
	for p in _people(property)["people"]:  # la que le sobra, también: si no, seguiría registrada
		if p["entry"] and p["entry"].name in names:
			names += [e.name for e in p.get("spare", ())]
		elif p.get("kept"):  # ya es de esta persona, aunque la otra vuelva a la lista
			_hand_over(p["entry"].name, p["mark"], p["row"] or p["guest"], p["name"])
	for name in frappe.get_all(ENTRY, filters={"name": ["in", names or [""]], "property": property, "status": REGISTERED},
	                           pluck="name"):
		_answer_entry(name, RETURNED)
	return _state(property)


@frappe.whitelist(methods=["POST"])
@require_perm("Guest", "handle_guests")
@retry_lost_race(turn=stay_property)
def nobody_else(reservation: str) -> dict:
	"""«No vino nadie más»: la reserva era para más personas de las que entraron, y no hay a quién apuntar."""
	property = _property_of(reservation)
	found = _people(property, reservation)
	count, size = sum(n["count"] for n in found["nameless"]), found["sizes"].get(reservation)  # la línea dice hasta cuántas
	answered = {"answered_on": now_datetime(), "answered_by": frappe.session.user}
	if count and found["nobody"]:
		said = found["nobody"][0]["entry"]
		frappe.db.set_value(ENTRY, said.name, {"line_no": size, **answered})
	elif count:
		frappe.get_doc({"doctype": ENTRY, "property": property, "reservation": reservation, "status": REGISTERED,
		                "source": NOBODY, "person_name": "-", "line_no": size, "active_key": f"nobody|{reservation}"[:140],
		                **answered}).insert(ignore_permissions=True)
	return _state(property)


@frappe.whitelist(methods=["POST"])
@require_perm("Guest", "handle_guests", scope={"entry": ENTRY})
@retry_lost_race(turn=property_of(ENTRY, "entry"))
def check_out_changed(entry: str, check_out: str) -> dict:
	"""«Hecho»: recepción cambió la salida de esa persona en el portal; `check_out` es la que leyó en la pantalla."""
	held = frappe.db.get_value(ENTRY, entry, ["property", "status"], as_dict=True, for_update=True) \
		if isinstance(entry, str) else None
	if not held or held.status != REGISTERED:
		frappe.throw(_("La lista cambió desde que la abrió. Recargue la página."))
	frappe.db.set_value(ENTRY, entry, "check_out", str(getdate(check_out)))
	return _state(held.property)


# ── completar los datos ──────────────────────────────────────────────────────────────────────────────────────────
def _property_of(reservation: str) -> str:
	property = frappe.db.get_value("Reservation", reservation, "property") if isinstance(reservation, str) else None
	if not property:
		frappe.throw(_("No se encontró la reserva."))
	_assert_uruguay(property)
	return property


def _person(reservation: str, row: str | None) -> dict:
	"""Con el hotel entero: de las demás estadías depende de quién es cada línea y si se pregunta por el nombre."""
	found = _people(_property_of(reservation))["people"]
	person = next((p for p in found if p["reservation"] == reservation and p["row"] == (row or None)), None)
	if not person:
		frappe.throw(_("La lista cambió desde que la abrió. Recargue la página."))
	return person


# lo del documento del titular decide el IVA: lo que ya está puesto se corrige en su ficha, no aquí
_DOCUMENT = {"document_type": "id_type", "document": "id_number", "document_country": "uy_document_country",
             "nationality": "nationality"}


def _held(p: dict) -> dict:
	"""Lo que está escrito en la ficha del titular o en la fila del acompañante, sin lo que se propone."""
	if not p["row"]:
		return frappe.db.get_value("Guest", p["guest"], ["id_type", "id_number", "uy_document_country", "nationality",
		                                                  "residence_country"], as_dict=True) or frappe._dict()
	return frappe.db.get_value("Stay Occupant", p["row"], ["id_type", "id_number", "uy_document_country", "nationality",
	                                                      "uy_residence_country as residence_country"], as_dict=True)


@frappe.whitelist(methods=["POST"])
@require_perm("Guest", "handle_guests")
@reads_only
def person(reservation: str, row: str | None = None) -> dict:
	"""Los datos de una persona para completarlos, y las imágenes de su documento que este usuario puede abrir."""
	from kamra.id_documents import documents_on_file

	p = _person(reservation, row)
	held, names = _held(p), {code: name for name, code in _Countries().codes.items()}
	docs = [d for d in documents_on_file(frappe.get_doc("Reservation", reservation))
	        if d["kind"] == "id" and d["row"] == p["row"]]
	return {
		"reservation": reservation, "row": p["row"], "guest": p["guest"], "name": p["name"], "room": p["room"],
		"first_names": p["first_names"], "last_names": p["last_names"], "names_ok": p["names_ok"],
		"gender": p["gender"] or "", "birth": str(p["birth"] or ""), "document": p["document"] or "",
		"document_type": p["document_type"] or "", "document_country": names.get(p["document_country"], ""),
		"nationality": held.nationality or "", "residence": names.get(p["residence"], ""),
		# del titular solo se rellena lo que falta
		"locked": [k for k, f in _DOCUMENT.items() if not p["row"] and (p[k] if k != "document" else held.id_number)],
		"missing": p["missing"], "documents": docs,
	}


@frappe.whitelist(methods=["POST"])
@require_perm("Guest", "handle_guests")
@retry_lost_race(turn=stay_property)
def save_person(reservation: str, values, row: str | None = None, agreed: float | None = None) -> dict:
	"""Guarda lo que recepción completó, en la ficha del titular o en la fila del acompañante: `values` solo trae lo que se
	escribió (first_names y last_names, gender, birth, residence, document, document_type, document_country, nationality).

	Si rellenar el documento del titular cambia el IVA, no guarda nada y contesta {needs_agreement, difference}: la pantalla
	lo dice y vuelve a llamar con `agreed` (esa diferencia). Si no, contesta la pantalla entera (`state`) y, con la factura ya emitida
	y otro IVA, `invoice_kept`."""
	p = _person(reservation, row)
	values = {k: v for k, v in (frappe.parse_json(values) or {}).items() if v not in (None, "")}
	changes = _checked(values, p)
	if p["row"]:
		_save_companion(p, changes)
		return _state(_property_of(reservation))
	out = _fill_document(reservation, p, changes, agreed)
	if out.get("needs_agreement"):
		return out
	_save_main(p, changes)
	return {**_state(_property_of(reservation)), **out}


def _checked(values: dict, p: dict) -> dict:
	known = {"first_names", "last_names", "gender", "birth", "residence", *_DOCUMENT}
	if set(values) - known:
		frappe.throw(_("Esto no se cambia desde aquí."))
	out = {k: str(v) for k, v in values.items()}
	for k in ("first_names", "last_names"):
		if k in out:
			out[k] = rihp.clean(out[k])[:70]
	if ("first_names" in out) != ("last_names" in out) or not all(out.get(k, "-") for k in ("first_names", "last_names")):
		frappe.throw(_("Escriba los nombres y los apellidos, cada uno en su casilla."))
	if not all(rihp.latin(out.get(k)) for k in ("first_names", "last_names")):
		frappe.throw(_("Escriba el nombre con letras latinas, como figura en el documento."))
	if out.get("gender", GENDERS[0]) not in GENDERS:
		frappe.throw(_("El sexo es F o M, como en el documento."))
	if "birth" in out:
		day = getdate(out["birth"])
		if day > getdate(nowdate()) or day.year < getdate(nowdate()).year - 120:
			frappe.throw(_("Revise la fecha de nacimiento."))
		out["birth"] = str(day)
	for k in ("residence", "document_country"):
		if k in out and not frappe.db.exists("Country", out[k]):
			frappe.throw(_("Elija el país de la lista."))
	if "nationality" in out and not connector._nationality(out["nationality"]):
		frappe.throw(_("Elija la nacionalidad de la lista."))
	if "document" in out:
		out["document"] = rihp.clean(out["document"])[:40]
		if not rihp.document_number(out["document"]):
			frappe.throw(_("Revise el número de documento."))
	if "document_type" in out and out["document_type"] not in rihp.TYPES:
		frappe.throw(_("Elija el tipo de documento de la lista."))
	if not p["row"]:
		held = _held(p)
		for k, field in _DOCUMENT.items():
			if k in out and held.get(field):
				if out[k] == held[field]:
					del out[k]
				else:
					frappe.throw(_("El documento del titular decide el IVA: corríjalo en la ficha del huésped."))
	return out


def _save_companion(p: dict, changes: dict) -> None:
	"""Sin pasar por la reserva: ni su precio (la edad no se toca) ni sus ganchos."""
	to = {"gender": "gender", "birth": "date_of_birth", "residence": "uy_residence_country", "document": "id_number",
	      "document_type": "id_type", "document_country": "uy_document_country", "nationality": "nationality",
	      "first_names": "uy_first_names", "last_names": "uy_last_names"}
	row = {to[k]: v for k, v in changes.items()}
	if "first_names" in changes:
		row["full_name"] = f"{changes['first_names']} {changes['last_names']}"
		if "document" in changes:  # con otro documento, la línea puede ser de otra persona
			frappe.db.set_value("Stay Occupant", p["row"], "id_number", changes["document"])
		_rename(p, row["full_name"], again="document" in changes)
	if row:
		frappe.db.set_value("Stay Occupant", p["row"], row)
		frappe.clear_document_cache("Reservation", p["reservation"])
		_log(p, changes)


def _save_main(p: dict, changes: dict) -> None:
	"""El sexo, la fecha de nacimiento y la residencia, sin eventos: no deciden nada del dinero (guardar la residencia por
	la ficha volvería a calcular el IVA: fiscal.events.GUEST_INPUTS). El nombre, por la ficha: lo copian la reserva y la
	cuenta."""
	plain = {f: changes[k] for k, f in (("gender", "gender"), ("birth", "date_of_birth"), ("residence", "residence_country"))
	         if k in changes}
	res = frappe.get_doc("Reservation", p["reservation"])
	_only_theirs(res, p, changes)
	guest = res.guest
	if plain:
		frappe.db.set_value("Guest", guest, plain)
	if "first_names" in changes:
		first, last = changes["first_names"], changes["last_names"]
		_rename(p, f"{first} {last}", again="document" in changes)
		doc = frappe.get_doc("Guest", guest)
		doc.update({"first_name": first, "last_name": last, NAMES_OK: last})
		doc.save(ignore_permissions=True)
	if changes:
		_log(p, changes)


def _only_theirs(res, p: dict, changes: dict) -> None:
	"""La ficha puede ser también la de otra habitación (un grupo con un solo titular): lo que se escriba aquí de la persona
	saldría en las dos. Confirmar el nombre que ya tiene no cambia nada en la otra, y lo que a la ficha le falta es de quien
	lleva ese documento: se guarda en su línea, no en la que lo repite (`same_as`). Sin documento no se sabe de quién es:
	primero, el suyo, que le da su propia ficha."""
	from kamra.guest_documents import _sharing

	def words(name):
		return sorted(name.casefold().split())

	told = set(changes) - set(_DOCUMENT)
	if "first_names" in told and words(f"{changes['first_names']} {changes['last_names']}") == words(p["name"]):
		told -= {"first_names", "last_names"}
	others = _sharing(res) if told else []
	had = {"gender": p["gender"] in GENDERS, "birth": p["birth"] and "birth" not in p["missing"],
	       "residence": p["residence"] and not p["residence_proposed"]}
	if others and (not p["mark"] or any(had.get(k, True) for k in told) or _person(res.name, None)["same_as"]):
		room = frappe.db.get_value("Reservation", others[0].name, "room")
		frappe.throw(_("Esta ficha es también la de la habitación {0}. Si aquí se aloja otra persona, escriba quién es en la estadía.")
		             .format((room and frappe.db.get_value("Room", room, "room_number")) or others[0].name))


def _rename(p: dict, name: str, again: bool = False) -> None:
	"""La línea que la persona ya tenga la sigue reconociendo con el nombre corregido. `again`: su documento acaba de cambiar."""
	if again:
		p = _person(p["reservation"], p["row"])
	if p.get("kept"):  # la otra persona ya no hace falta para saber de quién es
		_hand_over(p["entry"].name, p["mark"], p["row"] or p["guest"], name)
	elif p["entry"]:
		frappe.db.set_value(ENTRY, p["entry"].name, "person_name", name[:140])


def _log(p: dict, changes: dict) -> None:
	from kamra.savings import log_action

	# los nombres de los campos, nunca lo escrito
	log_action("guest_register_details", "Reservation", p["reservation"],
	           frappe.db.get_value("Reservation", p["reservation"], "property"),
	           rationale=f"Guest register details completed: {', '.join(sorted(changes))}")


def _invoice_out(reservation: str) -> bool:
	"""Si la estadía ya tiene su factura: la del conector, la de Caja Mayor o la cuenta cerrada."""
	return bool(connector._invoiced(reservation)
	            or frappe.db.exists("UY Cash Movement", {"reservation": reservation, "invoice_state": ["in", ["issued", "pending", "needs_attention"]]})
	            or frappe.db.exists("Folio", {"reservation": reservation, "status": "Closed", "folio_type": ["!=", "Account"]}))


def _fill_document(reservation: str, p: dict, changes: dict, agreed) -> dict:
	"""Rellena lo que falta del documento del titular (quita de `changes` lo que guarda)."""
	given = {f: changes[k] for k, f in _DOCUMENT.items() if k in changes}
	if not given:
		return {}
	moves = _tax_moves(reservation, p["guest"], given) if p["in_house"] else 0
	issued = bool(moves) and _invoice_out(reservation)
	if moves and not issued and (agreed is None or abs(flt(agreed) - moves) >= 0.005):
		return {"needs_agreement": 1, "difference": moves}
	from kamra.guest_documents import own_profile

	res = frappe.get_doc("Reservation", reservation)
	guest = own_profile(res, given, given.get("uy_document_country"), at_desk=True)
	_only_theirs(res, p, changes)  # antes de mover el IVA
	if moves and not issued:
		doc = frappe.get_doc("Guest", guest)
		doc.update(given)
		doc.save(ignore_permissions=True)  # con sus eventos: el IVA de las noches y los enlaces de pago (fiscal.events)
	else:
		frappe.db.set_value("Guest", guest, given)
	return {"invoice_kept": 1} if issued else {}


def _tax_moves(reservation: str, guest: str, given: dict) -> float:
	"""Cuánto cambia el IVA de la estadía (noches y extras) con esos datos en la ficha: lo que hará fiscal.events._redo al
	guardarlos. Solo lo calcula, con la reserva en memoria: a core se le pregunta, y nada se guarda."""
	from kamra_uy.booking.residence import _tax_with_extras
	from kamra_uy.fiscal import events

	res = frappe.get_doc("Reservation", reservation)
	was = _tax_with_extras(res)
	frappe.db.savepoint(_SAVEPOINT)
	try:
		frappe.db.set_value("Guest", guest, given, update_modified=False)
		try:
			connector.adjust_iva(res)
		except Exception:  # core no contesta: las reglas de Kamra, como al guardarlo
			res = frappe.get_doc("Reservation", reservation)
			events._iva_without_core(res)
		return flt(_tax_with_extras(res) - was, 2)
	finally:
		frappe.db.rollback(save_point=_SAVEPOINT)
		frappe.clear_document_cache("Guest", guest)


# ── borrar los datos de un huésped ───────────────────────────────────────────────────────────────────────────────
def on_guest_erased(guest: str, alias: str, reservations: list[str], was=None) -> None:
	"""kamra.privacy.erase_guest: sus apellidos confirmados, los nombres de sus acompañantes y lo que dicen sus líneas del
	registro. Queda que hubo una persona, cuándo entró y cuándo salió. `was`: su ficha como estaba. En un grupo con un solo
	titular, de quién es cada línea lo dice el documento, no la habitación en que nació (`_assign`)."""
	frappe.db.set_value("Guest", guest, NAMES_OK, None, update_modified=False)
	if not reservations:
		return
	frappe.db.set_value("Stay Occupant", {"parenttype": "Reservation", "parent": ["in", reservations]},
	                    {"uy_first_names": None, "uy_last_names": None}, update_modified=False)
	was = was or frappe._dict()
	number, mine = was.get("id_number") or "", _mark(was.get("id_number"))
	fields = ["name", "reservation", "main", "row", "mark", "person_name", "source", "status", "check_in", "check_out"]

	def profile(name) -> dict:
		return frappe.db.get_value("Guest", name, ["id_number", "full_name"], as_dict=True) or frappe._dict()

	def of_who_booked(e) -> bool:
		"""Nació en su habitación, y es de quien reservó las dos."""
		if not (e.main and e.mark and e.row and e.row != guest) or e.mark == mine:
			return False
		booker = profile(e.row)
		return _mark(booker.id_number) == e.mark or ("•" in (booker.id_number or "") and _alike(e.person_name, booker.full_name))

	here = frappe.get_all(ENTRY, filters={"reservation": ["in", reservations]}, fields=fields)
	theirs = [e for e in here if not of_who_booked(e)]
	stays = frappe.get_all("Reservation", filters={"name": ["in", reservations], "status": ["not in", ["Cancelled", "No Show"]]},
	                       fields=["name", "check_in_date as check_in", "check_out_date as check_out"])
	lined = {e.reservation: e for e in theirs if e.main and e.status in ACTIVE}
	# las que nacieron con su ficha en otra habitación, que ya es de otra persona
	away = {"row": guest, "reservation": ["not in", reservations], "mark": ["is", "set"]}
	for e in frappe.get_all(ENTRY, filters=away, fields=fields):
		now = frappe.db.get_value("Reservation", e.reservation, ["guest", "guest_name"], as_dict=True) or frappe._dict()
		mark = _mark(profile(now.guest).id_number) if now.guest else ""
		if e.mark == mark or (e.mark != mine and _same_name(e.person_name, now.guest_name)
		                      and not ("•" in number and _same_name(e.person_name, was.get("full_name")))):
			continue  # es de quien está ahí
		near = [s for s in stays if e.check_in and _together(e, s)]
		if e.source == BY_HAND and now.guest and any(s.name in lined and lined[s.name].mark == e.mark for s in near):
			_hand_over(e.name, mark, now.guest, now.guest_name or "")  # marcadas a mano las dos (`_assign`)
			continue
		theirs.append(e)
		stay = next((s for s in near if s.name not in lined), None)
		if stay and e.status in ACTIVE:  # sin su documento, solo su estadía dice que ya está en el portal
			lined[stay.name] = e
			frappe.db.set_value(ENTRY, e.name, "reservation", stay.name, update_modified=False)
	frappe.db.set_value(ENTRY, {"name": ["in", [e.name for e in theirs] or [""]]}, {"mark": None, "others": None},
	                    update_modified=False)
	frappe.db.set_value(ENTRY, {"name": ["in", [e.name for e in theirs if e.main] or [""]]}, "person_name", alias,
	                    update_modified=False)
