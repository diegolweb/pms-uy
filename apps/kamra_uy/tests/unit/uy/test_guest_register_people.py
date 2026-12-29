"""86F: en el registro de huéspedes, marcar a uno nunca marca a otro. `_party_of`, `_match` y `_entry` de verdad, sin base, con
TODAS las estadías de hasta tres personas (mismo nombre o distinto; sin documento, con el suyo o con uno compartido), cada una
marcada a mano, por archivo o sin marcar, y lo que recepción puede hacer después: una cosa, y con dos personas, dos seguidas
(con tres y dos seguidas son minutos: `HR_REGISTER_STEPS=2`). Gente inventada."""

import importlib
import itertools
import os
import sys
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from kamra_uy.pure import guest_register as rihp

IN = datetime(2026, 12, 28, 10)
SHARED = "777"


class Row(dict):
    __getattr__ = dict.get
    __setattr__ = dict.__setitem__


class Countries:
    iso = staticmethod(lambda _name: "AR")
    nationality = staticmethod(lambda value: value)


class Taken(Exception):
    """«Clave mientras vale debe ser único»."""


@pytest.fixture(scope="module")
def reg():
    frappe = MagicMock(_dict=Row)
    utils = MagicMock(cint=lambda v: int(v or 0), get_datetime=lambda v: v, getdate=lambda v: v.date() if isinstance(v, datetime)
                      else v if isinstance(v, date) else date.fromisoformat(str(v)))
    connector = SimpleNamespace(_full_number=lambda number, *_: None if "•" in (number or "") else number)
    fakes = {"frappe": frappe, "frappe.utils": utils, "kamra": MagicMock(), "kamra.authz": MagicMock(),
             "kamra.lost_race": MagicMock(), "kamra.reads": MagicMock(),
             "kamra_uy.fiscal": SimpleNamespace(connector=connector, model=SimpleNamespace(document_country=lambda *_: "AR"))}
    name = "kamra_uy.guest_register"
    with patch.dict(sys.modules, fakes):
        sys.modules.pop(name, None)
        module = importlib.import_module(name)
    sys.modules.pop(name, None)
    module._mark = lambda number: rihp.document_number(number).casefold()
    module._size = lambda stay: stay.adults
    return module


class Stay:
    """Una estadía y su registro. Cada persona lleva quién es (`who`), que el código no ve."""

    def __init__(self, reg, party):
        self.reg, self.lines, self.serial = reg, [], itertools.count(1)
        self.people = [Row(who=i, name=n, doc=doc, id=self.new()) for i, (n, doc) in enumerate(party)]
        self.like = {p.who: {p.who} for p in self.people}  # con quién fue idéntico en todo lo apuntado
        self.marked, self.stale = set(), []
        self.compare()
        reg.frappe.get_doc = self.get_doc
        reg.frappe.db.exists = lambda _doctype, f: any(e.active_key == f["active_key"] for e in self.lines)

    def new(self):
        return f"id{next(self.serial)}"

    def get_doc(self, values):
        def insert(**_):
            if any(e.active_key == values["active_key"] for e in self.lines):
                raise Taken
            self.lines.append(Row(values, name=self.new(), creation=IN + timedelta(hours=1)))
        return SimpleNamespace(insert=insert)

    def compare(self):
        for a, b in itertools.permutations(self.people, 2):
            if (a.name, a.doc) == (b.name, b.doc):
                self.like[a.who].add(b.who)

    def one_person_twice(self):
        """El titular, apuntado además en la lista con su documento: una sola persona (test_guest_register)."""
        main, *others = self.people
        return main.doc and any((o.name, o.doc) == (main.name, main.doc) for o in others)

    def seen(self):
        main, *others = self.people
        stay = Row(name="R1", guest=main.id, guest_name=main.name, status="Checked In", actual_check_in=IN, adults=len(self.people),
                   check_out_date=date(2026, 12, 30))
        guest = Row(name=main.id, full_name=main.name, id_number=main.doc)
        rows = [Row(name=o.id, full_name=o.name, id_number=o.doc, arrived_at=o.arrived) for o in others]
        found, _lacking = self.reg._party_of(stay, guest, rows, Countries)
        self.reg._match(self.lines, found)
        who = {p.id: p.who for p in self.people}
        return {who[p["row"] or p["guest"]]: p for p in found}, len(found)

    def mark(self, who, source):
        self.reg._entry(self.seen()[0][who], source=source, status="Registered")
        self.marked.add(who)

    # lo que puede pasar después
    def save(self):
        for p in self.people[1:]:
            p.id = self.new()

    def write(self, i):
        """Otro número: quien estaba en el portal con el suyo deja de estarlo. Si no tenía ninguno, es el que faltaba."""
        p, entry = self.people[i], self.seen()[0][self.people[i].who].get("entry")
        twin = next((o.who for o in self.people if o is not p and (o.name, o.doc) == (p.name, p.doc) and o.who not in self.marked), None)
        p.doc = f"new{i}"
        if entry and entry.mark not in ("", p.doc):
            self.marked.discard(p.who if p.who in self.marked else min(self.like[p.who] & self.marked, default=p.who))
            if twin is None:
                self.stale.append(entry)
            else:  # otro igual lleva ese documento, y el documento está en el portal
                self.marked.add(twin)

    def write_and_save(self, i):
        self.write(i)
        self.save()

    def cross(self, i):
        """Los documentos de dos estaban cruzados: se corrigen y se guarda la lista."""
        a, b = self.people[i], self.people[(i + 1) % len(self.people)]
        if a.doc and b.doc:  # con quien llegó después sin documento no hay cruce
            a.doc, b.doc = b.doc, a.doc
        self.save()

    def lead(self, i):
        """Otro pasa a ser el titular, con su ficha, y el que era queda en la lista."""
        self.people[0], self.people[i] = self.people[i], self.people[0]
        for p in self.people:
            p.id = self.new()

    def come(self):
        """Llega otra persona, con el mismo nombre, y todavía sin documento."""
        self.people.append(Row(who=len(self.people), name="Juan Paz", doc="", id=self.new(), arrived=IN + timedelta(hours=2)))
        self.like[len(self.people) - 1] = {len(self.people) - 1}

    def undo(self, i):
        who = self.people[i].who
        found = self.seen()[0][who]
        entry = found.get("entry")
        if entry:
            self.lines.remove(entry)
            for e in found.get("spare", ()):
                self.lines.remove(e)
                self.stale.remove(e)
            self.marked.discard(who if who in self.marked else min(self.like[who] & self.marked, default=who))

    def tap(self, i):
        """«Ya está en el portal» en quien sigue en la lista."""
        who = self.people[i].who
        if not self.seen()[0][who].get("entry"):
            self.mark(who, self.reg.BY_HAND)
            if len(self.marked) < len(self.lines) - len(self.stale):  # figuraba marcado otro idéntico: ahora, los dos
                self.marked.add(min(self.like[who] - self.marked))

    def wrong(self):
        found, shown = self.seen()
        if shown != len(self.people) or len(found) != shown:
            return "alguien falta o sale dos veces"
        got = {w for w, p in found.items() if p.get("entry")}
        if len(got) != len(self.lines) - len(self.stale) or len(got) != len(self.marked):
            return f"no cuadra el número: marcados {self.marked}, figuran {got}"
        for who in got ^ self.marked:
            if not self.like[who] & ((got ^ self.marked) - {who}):
                return f"marcados {self.marked}, figuran {got}"
        return None


def parties():
    for size in (1, 2, 3):
        for party in itertools.product(*[[(n, doc) for n in ("Juan Paz", f"Otro {'ABC'[i]}") for doc in ("", f"10{i}", SHARED)]
                                         for i in range(size)]):
            if party[0][1] and party[0] in party[1:]:
                continue  # el titular apuntado además en la lista: una sola persona (test_guest_register)
            yield party


def marks(reg, party):
    """A mano, cualquiera; por archivo, quien tiene documento y es el primero que lo lleva."""
    docs = [doc for _n, doc in party]
    ways = [("", reg.BY_HAND) + ((reg.BY_FILE,) if doc and docs.index(doc) == i else ()) for i, doc in enumerate(docs)]
    return [m for m in itertools.product(*ways) if any(m)]


def after(size):
    one = [("save",), ("come",)] + [(what, i) for what in ("write", "write_and_save", "undo", "tap") for i in range(size)]
    one += [("lead", i) for i in range(1, size)]
    one += [("cross", i) for i in range(size if size > 2 else size - 1)]
    two = size < 3 or os.environ.get("HR_REGISTER_STEPS") == "2"
    return [(), *((x,) for x in one), *(itertools.product(one, repeat=2) if two else ())]


def undecidable(then) -> bool:
    """Tres con el mismo nombre, y dos seguidas: a uno se le corrige el documento y otro pasa a ser el titular (hay que deshacer
    la entrada). Con lo que guarda la línea no siempre se sabe quién es."""
    did = {what for what, *_ in then}
    return "lead" in did and bool(did & {"write", "write_and_save"})


def told_apart(party) -> bool:
    """Cada uno con su nombre y su documento: si no, o si además
    cambia el número, con los documentos cruzados no se sabe quién es quién."""
    return all(doc for _n, doc in party) and len({n for n, _doc in party}) == len({doc for _n, doc in party}) == len(party)


def test_who_is_marked_is_who_is_registered_whatever_happens_next(reg) -> None:
    bad, count = {}, 0
    for party in parties():
        steps = after(len(party))
        for ways in marks(reg, party):
            for then in steps:
                if len(party) == 3 and len({n for n, _doc in party}) == 1 and undecidable(then):
                    continue
                did = {what for what, *_ in then}
                if "cross" in did and (did & {"write", "write_and_save"} or not told_apart(party)):
                    continue
                stay, count = Stay(reg, party), count + 1
                try:
                    for i, source in enumerate(ways):
                        if source:
                            stay.mark(i, source)
                    wrong = stay.wrong()
                    for what, *i in then:
                        if wrong:
                            break
                        getattr(stay, what)(*i)
                        stay.compare()
                        if stay.one_person_twice():
                            break
                        wrong = stay.wrong()
                except Taken:
                    wrong = "clave repetida"
                if wrong:
                    bad.setdefault(tuple(what for what, *_ in then), []).append((party, ways, then, wrong))
    total = sum(map(len, bad.values()))
    shortest = [(len(bad[k]), k, bad[k][0]) for k in sorted(bad, key=len)][:12]
    assert not total, f"{total} de {count}: " + "\n".join(map(str, shortest))


def party(reg, size, main, *others):
    stay = Row(name="R1", guest="G1", guest_name="Juan Paz", status="Checked In", actual_check_in=IN, adults=size)
    rows = [Row(name=f"r{i}", **{"full_name": "Juan Paz", **o}) for i, o in enumerate(others)]
    return reg._party_of(stay, Row(name="G1", full_name="Juan Paz", **main), rows, Countries)


def test_a_namesake_is_the_main_guest_only_if_nothing_says_otherwise(reg) -> None:
    """La reserva era para uno, y en la lista hay otro que se llama igual."""
    mains = itertools.product(("", "100"), ("", "Male"), (None, "1980-05-06"))
    others = list(itertools.product(("", "100", "101"), ("", "Male", "Female"), (None, "1980-05-06", "2017-05-06"), (None, 9, 45, 46)))
    for doc, sex, birth in mains:
        for doc2, sex2, birth2, age in others:
            same_document = doc and doc == doc2
            another = (doc and doc2 and doc != doc2) or (sex and sex2 and sex != sex2 and not same_document)
            another = another or birth2 == "2017-05-06" or (not birth2 and age == 9)  # del 80, en 2026: 46 años
            found, _ = party(reg, 1, {"id_number": doc, "gender": sex, "date_of_birth": birth},
                             {"id_number": doc2, "gender": sex2, "date_of_birth": birth2, "age": age})
            assert len(found) == (2 if another else 1), (doc, sex, birth, doc2, sex2, birth2, age)


def test_nobody_else_came_holds_for_how_many_they_were(reg) -> None:
    """`said`: hasta cuántas personas se dijo. Apuntar a alguien, ser uno más, decirlo o deshacerlo, de cinco en cinco."""
    for start in (1, 2, 3):
        for steps in itertools.product(("named", "more", "said", "undone"), repeat=5):
            size, names, said = start, 0, []
            for step in steps:
                names += step == "named"
                size += step == "more"
                said = [size] if step == "said" else [] if step == "undone" else said
                _people, lacking = party(reg, size, {}, *({"full_name": f"Otro {'ABCDE'[i]}"} for i in range(names)))
                assert reg._unnamed(lacking, size, said) == max(0, size - max([1 + names, *said])), (start, steps, step)


# ── dos habitaciones con la ficha de quien reservó (86F, segunda parte) ─────────────────────────────────────────────
PEOPLE = {"P": ("Pablo", "Gil", "1111"), "R": ("Rita", "Sosa", "2222"), "S": ("Saúl", "Mora", "3333"), "C": ("Carla", "Paz", "4444")}


class Apart(Exception):
    """Marcadas a mano, dos líneas con un solo documento son dos personas: lo recorre `Apiece`."""


class Hotel:
    """Pablo reservó la 114 y la 115. `real`: quién está de verdad en cada una. En el portal hay documentos: `portal`, de quién
    son (sin documento, a mano: de quien está en la habitación). `before`: una línea se hizo con el documento de quien reservó
    y después se escribió el de quien está; para `own_profile`, de Kamra, es la misma ficha, y la línea la sigue. Si eso
    acaba mal, queda aparte."""

    before = False

    def __init__(self, reg, real, numbered, second, companion):
        self.reg, self.real, self.lines, self.portal, self.serial = reg, real, [], set(), itertools.count(1)
        shared = Row(name="G0", first="Pablo", last="Gil", doc="1111" if numbered else "", sex="P" if numbered else "", ok="")
        self.guest = [shared, shared]
        self.status = ["Checked In", second]
        self.companion = Row(name=self.new(), id_number="4444", full_name="Carla Paz", gender="Female") if companion else None
        reg.frappe.get_doc = self.get_doc
        reg.frappe.db.exists = lambda _doctype, f: any(e.active_key == f["active_key"] for e in self.lines)
        reg._coming = self.coming

    def new(self):
        return f"id{next(self.serial)}"

    def get_doc(self, values):
        def insert(**_):
            if any(e.active_key == values["active_key"] for e in self.lines):
                raise Taken
            self.lines.append(Row(values, name=self.new(), creation=IN + timedelta(hours=1)))
        return SimpleNamespace(insert=insert)

    def coming(self, _property, _lines, names=None):
        g = self.guest[1]
        if self.status[1] != "Confirmed" or names and f"{g.first} {g.last}" not in names:
            return []
        return [{"mark": g.doc, "check_in": "2026-12-28", "check_out": "2026-12-30", "row": None, "guest": g.name,
                 "name": f"{g.first} {g.last}"}]

    def seen(self):
        parties = {}
        for i, g in enumerate(self.guest):
            if self.status[i] == "Confirmed":
                continue
            rows = [self.companion] if i and self.companion else []
            stay = Row(name=f"R{i}", guest=g.name, status=self.status[i], actual_check_in=IN, adults=1 + len(rows),
                       check_out_date=date(2026, 12, 30), room_number=f"11{4 + i}")
            guest = Row(name=g.name, full_name=f"{g.first} {g.last}", first_name=g.first, last_name=g.last, id_number=g.doc,
                        gender=g.sex, uy_last_names=g.ok)
            parties[f"R{i}"], _ = self.reg._party_of(stay, guest, rows, Countries)
        entries = {}
        for e in self.lines:
            entries.setdefault(e.reservation, []).append(e)
        self.reg._assign("H", entries, parties)
        people = [p for party in parties.values() for p in party]
        self.reg._borrowed_names("H", people)
        self.reg._repeated(people)
        return people

    def at(self, i):
        return next((p for p in self.seen() if p["reservation"] == f"R{i}" and not p["row"]), None)

    def whose(self, p):
        if p["mark"]:
            return next(k for k, v in PEOPLE.items() if v[2] == p["mark"])
        return self.real[int(p["reservation"][1])]

    # lo que hace recepción
    def number(self, i):
        g, doc = self.guest[i], PEOPLE[self.real[i]][2]
        shared = self.guest[0] is self.guest[1]
        if g.doc == doc:
            return
        if g.doc and not shared:  # otro número en la ficha de quien reservó: el sexo se pide otra vez
            p = self.at(i)
            self.before |= bool(p and p["entry"] and p["entry"].mark == g.doc)
            g.update(doc=doc, sex="")
        elif shared:
            if not g.doc:
                g.sex = ""
            self.guest[i] = Row(g, name="G1", doc=doc, sex="", ok="")
        else:
            g.doc = doc

    def name(self, i):
        """«Está bien» o «Corregir», y el sexo: con el documento ya puesto."""
        g, (first, last, doc) = self.guest[i], PEOPLE[self.real[i]]
        if g.doc != doc or self.status[i] == "Confirmed":
            return
        p = self.at(i)
        if p["entry"]:
            p["entry"].person_name = f"{first} {last}"
        g.update(first=first, last=last, ok=last, sex=g.sex or self.real[i])

    def both(self, i):
        self.number(i)
        self.name(i)

    def hand(self, i):
        p = self.at(i)
        if p and not p["entry"]:
            self.reg._entry(p, source=self.reg.BY_HAND, status="Registered")
            if self.whose(p) in self.portal:  # dos líneas con un documento: `Apiece`
                raise Apart
            self.portal.add(self.whose(p))

    def download(self, _i):
        for p in self.seen():
            if not p["entry"] and not p["same_as"] and p["mark"] and p["names_ok"] and p["gender"]:
                who = self.whose(p)
                assert p["name"] == " ".join(PEOPLE[who][:2]), f"{who} baja con el nombre de otro: {p['name']}"
                assert p["gender"] in (who, "Female"), f"{who} baja con el sexo de otro"
                assert who not in self.portal, f"{who} baja dos veces"
                self.reg._entry(p, source=self.reg.BY_FILE, status="Registered")
                self.portal.add(who)

    def undo(self, i):
        p = self.at(i)
        if p and p["entry"]:
            gone = {e.name for e in (p["entry"], *p.get("spare", ()))}
            self.lines = [e for e in self.lines if e.name not in gone]
            who = self.whose(p)
            if not any(o["entry"] for o in self.seen() if self.whose(o) == who):  # marcado a mano en las dos: queda la otra
                self.portal.discard(who)

    def arrive(self, _i):
        if self.status[1] == "Confirmed":
            self.status[1] = "Checked In"

    def leave(self, i):
        if self.status[i] == "Checked In":
            self.status[i] = "Checked Out"

    def save(self, _i):
        if self.companion:
            self.companion.name = self.new()

    def check(self):
        shown = {}
        for p in self.seen():
            shown.setdefault(self.whose(p), []).append(bool(p["entry"]))
        for who, entries in shown.items():
            assert any(entries) == (who in self.portal), f"{who}: figura {entries}, y en el portal están {self.portal}"

    def finish(self):
        """Al final llegan todos y se completa a cada uno: quien entró está en el portal, y una vez."""
        self.arrive(0)
        for i in (0, 1):
            self.both(i)
        self.check()
        self.download(0)
        self.check()
        inside = {*self.real, *(["C"] if self.companion else [])}
        assert inside <= self.portal, f"no salen: {inside - self.portal}"


@pytest.mark.parametrize("real", [("P", "R"), ("R", "P"), ("R", "S")], ids="".join)
def test_two_rooms_on_one_profile_whoever_is_in_each(reg, monkeypatch, real) -> None:
    monkeypatch.setattr(reg, "_coming", None)
    steps = [(what, i) for what in ("number", "name", "both", "hand", "undo", "leave") for i in (0, 1)]
    steps += [("download", 0), ("arrive", 0), ("save", 0)]
    size = 4 if os.environ.get("HR_REGISTER_STEPS") == "2" else 2  # y al final, todos completados y descargados
    bad, count, apart = {}, 0, 0
    for start in itertools.product((real,), (True, False), ("Confirmed", "Checked In", "Checked Out"),
                                   (False, True)):
        for then in itertools.product(steps, repeat=size):
            if not start[3] and ("save", 0) in then:
                continue
            hotel, count = Hotel(reg, *start), count + 1
            try:
                for what, i in then:
                    getattr(hotel, what)(i)
                    hotel.check()
                hotel.finish()
            except Apart:
                apart += 1
            except (Taken, AssertionError) as e:
                if hotel.before:
                    apart += 1
                    continue
                bad.setdefault(str(e).split("\n")[0], []).append((start, then))
    print(count, "combinaciones;", apart, "aparte")
    assert not bad, f"{sum(map(len, bad.values()))} de {count}: " + "\n".join(
        f"{len(v)} {k} {v[0]}" for k, v in sorted(bad.items(), key=lambda kv: -len(kv[1]))[:8])


class Apiece(Hotel):
    """Lo mismo, con la ficha de cada uno (87B): la habitación que ya salió también cuenta como compartida, y otro número en
    una ficha de uno solo es otra persona, sin su sexo. Al salir, además, el número puede quedar tapado («Verify & Discard»):
    el código ya no lo ve, y aquí se sabe de quién era. `doubt`: marcados a mano con el documento de quien no se aloja en
    ninguna; con el suyo pueden volver a la lista."""

    def __init__(self, *start):
        super().__init__(*start)
        self.doubt = set()

    def coming(self, _property, _lines, names=None):
        return [{**c, "document": c["mark"]} if "•" not in c["mark"] else {**c, "mark": "", "document": None}
                for c in super().coming(_property, _lines, names)]

    def whose(self, p):
        if p["hidden"]:
            i = int(p["reservation"][1])
            who = next(k for k, v in PEOPLE.items() if v[2][-3:] == p["hidden"][-3:])
            alone = not p["entry"] and self.guest[1 - i].doc == PEOPLE[who][2]  # ese documento, entero, lo lleva la otra
            return self.real[i] if alone or p["entry"] and not p["entry"].mark else who
        return super().whose(p)

    def number(self, i):
        g, doc = self.guest[i], PEOPLE[self.real[i]][2]
        if g.doc == doc or "•" in g.doc and self.status[i] == "Checked Out":
            return
        if g.doc or self.guest[0] is self.guest[1]:
            g.sex = g.sex if g.doc and self.guest[0] is self.guest[1] else ""
        if self.guest[0] is self.guest[1]:
            self.guest[i] = Row(g, name="G1", doc=doc, sex="", ok="")
        else:
            g.doc = doc

    def hand(self, i):
        """Si el documento ya tenía su línea, esta dice que también está quien se aloja aquí; y si aquella fue a mano, quien se
        aloja allí."""
        p, other = self.at(i), self.at(1 - i)
        if not p or p["entry"]:
            return
        who, two = self.real[i] if p["hidden"] else self.whose(p), {self.real[i]}
        if other and other["entry"] and other["entry"].source == self.reg.BY_HAND:
            two.add(self.real[1 - i])
        self.reg._entry(p, source=self.reg.BY_HAND, status="Registered")
        if who in self.portal or p["hidden"] and "P" in self.portal:
            if "P" in self.real:
                self.portal |= two
            else:
                self.doubt |= two
        self.portal.add(who)

    def hand_over(self, people, gone=None):
        for p in people:
            if p.get("kept") and p["entry"] is not gone:
                p["entry"].update(mark=p["mark"], row=p["row"] or p["guest"], person_name=p["name"])

    def name(self, i):
        if self.guest[i].doc == PEOPLE[self.real[i]][2] and self.at(i):  # `_rename`
            self.hand_over([self.at(i)])
        super().name(i)

    def undo(self, i):
        """De dos marcadas a mano queda una: la del documento, salvo que ya se escribiera quién es cada uno."""
        gone = (self.at(i) or {}).get("entry")
        self.hand_over(self.seen(), gone)  # `back_to_list`
        super().undo(i)
        if gone:
            self.portal -= {who for j, who in enumerate(self.real) if self.guest[j].doc == "1111"} - {"P"}

    def check(self):
        shown = {}
        for p in self.seen():
            shown.setdefault(self.whose(p), []).append(bool(p["entry"]))
        for who, entries in shown.items():
            assert any(entries) == (who in self.portal) or who in self.doubt, \
                f"{who}: figura {entries}, y en el portal están {self.portal}"

    def hide(self, i):
        if self.status[i] == "Checked In":
            self.status[i], g = "Checked Out", self.guest[i]
            g.doc = g.doc and "•" + g.doc[-3:]

    def finish(self):
        """Con el número tapado antes de bajar no puede ir en el archivo: sigue en la lista, o recepción dijo que ya estaba. Y si
        se tapó el de quien reservó sin que nadie escribiera otro, no hay cómo saber que era otra persona."""
        self.arrive(0)
        for i in (0, 1):
            self.both(i)
        self.check()
        self.download(0)
        self.check()
        inside = {*self.real, *(["C"] if self.companion else [])}
        inside -= {self.real[i] for i in (0, 1) if (p := self.at(i))["hidden"] and not (
            p["entry"] and p["entry"].source == self.reg.BY_FILE and PEOPLE[self.real[i]][2].endswith(p["hidden"][-3:]))}
        inside -= self.doubt
        assert inside <= self.portal, f"no salen: {inside - self.portal}"


@pytest.mark.parametrize("real", [("P", "R"), ("R", "P"), ("R", "S")], ids="".join)
def test_another_number_is_another_person_also_after_they_left(reg, monkeypatch, real) -> None:
    monkeypatch.setattr(reg, "_coming", None)
    steps = [(what, i) for what in ("number", "name", "both", "hand", "undo", "leave", "hide") for i in (0, 1)]
    steps += [("download", 0), ("arrive", 0), ("save", 0)]
    size = 3 if os.environ.get("HR_REGISTER_STEPS") == "2" else 2
    bad, count = {}, 0
    for start in itertools.product((real,), (True, False), ("Confirmed", "Checked In", "Checked Out"), (False, True)):
        for then in itertools.product(steps, repeat=size):
            if not start[3] and ("save", 0) in then:
                continue
            hotel, count = Apiece(reg, *start), count + 1
            try:
                for what, i in then:
                    getattr(hotel, what)(i)
                    hotel.check()
                hotel.finish()
            except (Taken, AssertionError) as e:
                bad.setdefault(str(e).split("\n")[0], []).append((start, then))
    assert not bad, f"{sum(map(len, bad.values()))} de {count}: " + "\n".join(
        f"{len(v)} {k} {v[0]}" for k, v in sorted(bad.items(), key=lambda kv: -len(kv[1]))[:12])


@pytest.mark.parametrize(("now", "same"), [("30111223", True), ("3011122", True), ("301112222", True), ("30112122", True),
                                           ("30.111.222", True), ("30555666", False), ("30111333", False), ("222", False)])
def test_a_letter_corrected_is_the_same_person(reg, now, same) -> None:
    entry = Row(mark="30111222", row="G1", person_name="Ana Ferro", others="", main=1)
    ana = {"mark": reg._mark(now), "document": now, "hidden": "", "row": None, "guest": "G1", "name": "Ana Ferro"}
    assert (reg._rank(entry, ana) == 0) is same
    assert reg._rank(entry, {**ana, "guest": "G2"}) is None or reg._mark(now) == entry.mark  # otra ficha: otra persona
