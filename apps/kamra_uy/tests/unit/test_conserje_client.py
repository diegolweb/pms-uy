"""La firma del cliente del conserje (HR-386, D-S386-7), sin frappe ni red: la sesión es un doble.

Los vectores son los de core (services/core/contract/signature-vectors.json), los mismos que verifica el conserje. Se
leen aquí, en el gate rápido, porque la imagen del gate completo no copia services/.
"""

import json
from pathlib import Path

import pytest

from kamra_uy.conserje.client import ConserjeClient, encode, signature_header
from kamra_uy.pure import core_signature

REPO = Path(__file__).resolve().parents[4]
VECTORS = json.loads((REPO / "services" / "core" / "contract" / "signature-vectors.json").read_text())["vectors"]
SECRET = "secreto-de-prueba-conserje-no-es-real-01"
NOW = 1796083200


class Response:
	def __init__(self, status: int, body=None):
		self.status_code = status
		self.content = b"" if body is None else json.dumps(body).encode()


class Session:
	"""Guarda cada petición (cabeceras y bytes) y contesta lo que se le da."""

	def __init__(self, *outcomes):
		self.outcomes = list(outcomes)
		self.calls = []

	def request(self, method, url, *, data=None, headers=None, timeout=None):
		self.calls.append({"method": method, "url": url, "data": data, "headers": dict(headers or {})})
		outcome = self.outcomes.pop(0)
		if isinstance(outcome, BaseException):
			raise outcome
		return outcome


def client(*outcomes) -> tuple[ConserjeClient, Session]:
	session = Session(*outcomes)
	return ConserjeClient("http://conserje.test/", SECRET, session=session, clock=lambda: NOW), session


@pytest.mark.parametrize("vector", VECTORS, ids=[v["name"] for v in VECTORS])
def test_the_header_is_the_one_of_each_vector(vector):
	assert signature_header(vector["secret"], vector["t"], vector["body"].encode()) == vector["header"]


def test_a_post_signs_exactly_the_bytes_it_sends():
	body = {"event_id": "ota:th-1:3", "property": "Hotel Ñandú", "message_count": 3}
	c, session = client(Response(202, {"accepted": True}))
	assert c.request("POST", "/v1/events/guest-message", body, idempotency_key="ota:th-1:3") == (202, {"accepted": True})
	call = session.calls[0]
	assert call["url"] == "http://conserje.test/v1/events/guest-message"
	assert call["data"] == encode(body) and json.loads(call["data"]) == body
	assert call["headers"]["Idempotency-Key"] == "ota:th-1:3"
	assert core_signature.verify(SECRET, call["headers"]["X-HR-Signature"], call["data"], NOW) == (True, "ok")


def test_a_get_signs_the_empty_body():
	c, session = client(Response(200, {"over_cap": False}))
	assert c.request("GET", "/v1/properties/HR/status")[0] == 200
	call = session.calls[0]
	assert call["data"] == b""
	assert call["headers"]["X-HR-Signature"] == f"t={NOW},v1={core_signature.sign(SECRET, NOW, b'')}"


def test_health_goes_unsigned_and_a_dead_network_never_raises():
	c, session = client(Response(200, {"ok": True, "db": "up"}), ConnectionError("conserje.test:8080 refused"))
	assert c.health() == (200, {"ok": True, "db": "up"})
	assert "X-HR-Signature" not in session.calls[0]["headers"]
	assert c.request("PUT", "/v1/properties/HR/settings", {}) == (None, {"error": "ConnectionError"})


def test_the_secret_never_shows():
	c, _ = client()
	assert SECRET not in repr(c) and SECRET not in str(c)
	assert repr(c) == "ConserjeClient('http://conserje.test')"
