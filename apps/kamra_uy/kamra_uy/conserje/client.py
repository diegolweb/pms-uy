"""El cliente HTTP del conserje (services/conserje, HR-387), sin frappe arriba (HR-386).

Habla JSON por la red interna. Todo lo de `/v1/events` y `/v1/properties` va firmado con
`X-HR-Signature: t=<unix>,v1=<hex>`, `v1 = HMAC-SHA256(secreto, "<t>." + cuerpo crudo)`
(kamra_uy.pure.core_signature, los mismos vectores que core); un `GET` firma `"<t>."` con el cuerpo vacío. Se firman
EXACTAMENTE los bytes que se mandan. Sin reintento propio: los reintentos son de la cola (kamra_uy.conserje.outbox),
siempre con la misma clave. Un fallo de red nunca lanza: vuelve `(None, {"error": "<Tipo>"})`. El secreto no sale
nunca en un repr, un log ni un error.

La URL y el secreto viven en site_config.json (`conserje_base_url`, `conserje_signing_secret`), nunca en la base.
"""

from __future__ import annotations

import json
import time

from kamra_uy.pure import core_signature

TIMEOUT = 5
SIGNED_PREFIXES = ("/v1/events/", "/v1/properties/")


def signature_header(secret: str, t: int, raw: bytes) -> str:
	"""La cabecera X-HR-Signature de un cuerpo crudo firmado en el instante `t`."""
	return f"t={int(t)},v1={core_signature.sign(secret, int(t), raw)}"


def encode(body: dict | None) -> bytes:
	"""Los bytes que se mandan (y se firman): JSON compacto en UTF-8; sin cuerpo, b""."""
	if body is None:
		return b""
	return json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()


class ConserjeClient:
	def __init__(self, base_url: str, secret: str, timeout: float = TIMEOUT, session=None, clock=time.time):
		self.base_url = (base_url or "").strip().rstrip("/")
		self.timeout = timeout
		self._secret = secret or ""
		self._clock = clock
		if session is None:
			import requests

			session = requests.Session()
		self._session = session

	def __repr__(self) -> str:
		return f"ConserjeClient({self.base_url!r})"

	__str__ = __repr__

	def request(
		self, method: str, path: str, body: dict | None = None, idempotency_key: str | None = None
	) -> tuple[int | None, dict]:
		"""(status, json) — status None si no respondió. Firma EXACTAMENTE los bytes que manda.
		Sin reintento propio (lo hace la cola). Nunca lanza por red: (None, {"error": "<Tipo>"})."""
		raw = encode(body)
		headers = {"Accept": "application/json"}
		if body is not None:
			headers["Content-Type"] = "application/json"
		if idempotency_key:
			headers["Idempotency-Key"] = idempotency_key
		if path.startswith(SIGNED_PREFIXES):
			headers["X-HR-Signature"] = signature_header(self._secret, int(self._clock()), raw)
		return self._send(method, path, raw, headers)

	def health(self) -> tuple[int | None, dict]:
		"""GET /v1/health, sin firma."""
		return self._send("GET", "/v1/health", b"", {"Accept": "application/json"})

	def _send(self, method: str, path: str, raw: bytes, headers: dict) -> tuple[int | None, dict]:
		try:
			resp = self._session.request(
				method, f"{self.base_url}{path}", data=raw, headers=headers, timeout=self.timeout
			)
		except Exception as exc:  # red, tiempo, DNS: la cola reintenta; nunca el mensaje (puede llevar la URL)
			return None, {"error": type(exc).__name__}
		try:
			parsed = json.loads(resp.content) if resp.content else {}
		except (UnicodeDecodeError, ValueError):
			parsed = {}
		return resp.status_code, parsed if isinstance(parsed, dict) else {}


def conf() -> tuple[str, str] | None:
	"""(conserje_base_url, conserje_signing_secret) de site_config.json, o None sin la URL: sin ella, nada de lo del
	conserje hace nada (ni filas ni red). El secreto puede faltar o ser corto: lo dice la señal del vigía."""
	import frappe

	url = (frappe.conf.get("conserje_base_url") or "").strip().rstrip("/")
	if not url:
		return None
	return url, (frappe.conf.get("conserje_signing_secret") or "").strip()


def secret_ok(secret: str) -> bool:
	"""El secreto firma de verdad: al menos 32 caracteres (D-S386-3)."""
	return len(secret or "") >= 32
