"""La línea del CSV del Ministerio del Interior (86C), por el manual del portal, §7. Si una sola está mal, el portal no carga
ninguna. Gente inventada."""

import pytest

from kamra_uy.pure import guest_register as rihp

ANA = {"document": "3.111.222-X", "document_type": "Passport", "document_country": "AR", "last_names": "Núñez de la Peña",
       "first_names": "Ana  María", "names_ok": True, "gender": "Female", "nationality": "AR", "residence": "ES",
       "birth": "1985-09-25", "check_in": "2026-12-28", "check_out": "2027-01-02", "room": "101"}


def test_each_value_in_its_column() -> None:
    line = rihp.line(ANA)
    assert line == "3111222X;AR;PA;Núñez;de la Peña;Ana;María;F;AR;ES;25-09-1985;28-12-2026;02-01-2027;101"
    assert dict(zip(rihp.COLUMNS, line.split(";"), strict=True))["last_name_2"] == "de la Peña"


def test_the_example_of_the_manual() -> None:
    maria = {"document": "512353688487", "document_type": "National ID", "document_country": "UY", "last_names": "gonzalez",
             "first_names": "maria", "names_ok": True, "gender": "Female", "nationality": "UY", "residence": "UY",
             "birth": "1985-09-25", "check_in": "2014-09-08"}
    assert rihp.line(maria) == "512353688487;UY;CI;gonzalez;;maria;;F;UY;UY;25-09-1985;08-09-2014;;"


def test_the_file_has_no_header_no_bom_and_no_empty_last_line() -> None:
    data = rihp.content([ANA, {**ANA, "document": "9"}]).encode()
    assert not data.startswith(b"\xef\xbb\xbf")
    assert data.count(b"\n") == 1
    assert b"\r" not in data
    assert [x.split(";")[0] for x in data.decode().split("\n")] == ["3111222X", "9"]


def test_no_value_breaks_the_line() -> None:
    line = rihp.line({**ANA, "last_names": 'Pérez; "el Tano"\nRuiz', "first_names": "D’Angelo", "room": "10;1"})  # noqa: RUF001 (el apóstrofo de un teclado de teléfono)
    assert line.count(";") == len(rihp.COLUMNS) - 1
    assert '"' not in line
    assert "\n" not in line
    assert line.split(";")[5] == "D'Angelo"


@pytest.mark.parametrize(("kamra", "portal"), [("National ID", "CI"), ("DNI", "CI"), ("RG", "CI"), ("Passport", "PA"),
                                               ("Other", "OTR")])
def test_types_of_document(kamra: str, portal: str) -> None:
    assert rihp.line({**ANA, "document_type": kamra}).split(";")[2] == portal


@pytest.mark.parametrize(("full", "names", "surnames"), [
    ("María Fernanda Rodríguez", "María Fernanda", "Rodríguez"),
    ("Juan de los Santos", "Juan", "de los Santos"),
    ("Ana Paula Souza da Silva", "Ana Paula", "Souza da Silva"),
    ("Juan Pérez García", "Juan", "Pérez García"),
    ("Carlos Di Lorenzo", "Carlos", "Di Lorenzo"),
    ("Ana Ferro", "Ana", "Ferro"),
    ("Cher", "Cher", ""),
])
def test_names_are_proposed_apart(full: str, names: str, surnames: str) -> None:
    assert rihp.propose(full) == (names, surnames)
    assert rihp.doubtful(full) is (len(full.split()) > 2)


def test_what_is_missing_keeps_the_person_out() -> None:
    assert rihp.missing(ANA) == []
    for field, says in (("document", "document"), ("document_type", "document_type"), ("document_country", "document_country"),
                        ("last_names", "last_name"), ("first_names", "first_name"), ("names_ok", "names"), ("gender", "sex"),
                        ("nationality", "nationality"), ("residence", "residence")):
        assert rihp.missing({**ANA, field: None}) == [says]
    assert rihp.missing({**ANA, "gender": "Other"}) == ["sex"]
    assert rihp.missing({**ANA, "document": "•••••3456"}) == ["document"]


def test_the_date_of_birth_is_only_asked_for_when_the_hotel_says_so() -> None:
    assert rihp.missing({**ANA, "birth": None}) == []
    assert rihp.line({**ANA, "birth": None}).split(";")[10] == ""
    assert rihp.missing({**ANA, "birth": None}, need_birth=True) == ["birth"]


def test_a_mistyped_year_keeps_the_person_out() -> None:
    # «85» en la casilla del año se guarda como 0085, y el portal rechaza el archivo entero
    assert rihp.missing({**ANA, "birth": "0085-03-04"}) == ["birth"]
    assert rihp.missing({**ANA, "birth": "2027-01-01"}) == ["birth"]
    assert rihp.missing({**ANA, "birth": "2026-12-28"}) == []


def test_a_country_the_portal_does_not_have() -> None:
    assert len(rihp.COUNTRIES) == 242
    curacao = {**ANA, "nationality": "CW"}
    assert rihp.missing(curacao) == ["country"]
    assert rihp.unknown_countries(curacao) == ["CW"]


@pytest.mark.parametrize(("name", "goes"), [
    ("Núñez de la Peña", True), ("Müller-Straße", True), ("D’Angelo", True), ("Łukasz Çelik", True), ("Nguyễn", True), ("Mª José", True),  # noqa: RUF001
    ("Иванов", False), ("王伟", False), ("محمد", False), ("Παπαδόπουλος", False), ("Ivаnov", False),  # noqa: RUF001 (la última lleva una а cirílica)
])
def test_the_portal_takes_the_latin_part_of_the_document(name: str, goes: bool) -> None:
    assert rihp.missing({**ANA, "last_names": name}) == ([] if goes else ["names"])
    assert rihp.missing({**ANA, "first_names": name}) == ([] if goes else ["names"])
