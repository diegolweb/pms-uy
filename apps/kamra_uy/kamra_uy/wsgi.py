"""La aplicación que sirve gunicorn (deploy/image/resources/start.sh): la de Frappe, con un tope al tamaño de la petición
de quien no ha entrado (HR-469).

Frappe lee y analiza el cuerpo entero, hasta 25 MB, antes de saber quién llama y antes de cualquier gancho
(frappe/app.py, `init_request` → `make_form_dict`). Aquí se mira solo el `Content-Length`, sin leer nada:

- por debajo del tope de su dirección (`LIMITS`, o `DEFAULT`), pasa sin más: es el camino de todas las peticiones;
- por encima, solo con una sesión del navegador viva, que se comprueba en la base. Una cookie inventada o caducada da
  401 (el panel pide entrar de nuevo) y sin cookie, 413. Con una clave (`Authorization`, como las lee Frappe), hasta
  `WITH_KEY`;
- sin `Content-Length` (por trozos) y sin sesión, 411: nginx siempre lo pone.

Los topes son al menos 4 veces lo que se manda de verdad: una reserva con notas, 2 KB; los avisos de core, Channex y
Meta, de 1 a 20 KB (Meta documenta hasta 3 MB); una foto del pre-check-in, que la página reduce a 1.600 px, hasta 1 MB.
"""

from __future__ import annotations

from urllib.parse import unquote

import frappe
from frappe import app as frappe_app
from werkzeug.exceptions import LengthRequired, RequestEntityTooLarge, RequestURITooLarge, Unauthorized
from werkzeug.wrappers import Request

from kamra_uy.puerta import method_of

KB, MB = 1024, 1024 * 1024
QUERY = 4 * KB  # gunicorn ya corta la primera línea en 4.094 bytes; aquí, por si alguien lo sube
DEFAULT = 256 * KB
WITH_KEY = 4 * MB
KEYS = frozenset({"token", "basic", "bearer"})  # frappe/auth.py, validate_auth: lo demás sigue como invitado
LIMITS = {
	"kamra.public_api.precheckin_upload_id": 6 * MB,  # Kamra no acepta más de 4 MB de foto (5,6 en base64)
	"kamra.public_api.precheckin_submit": 12 * MB,  # la foto del documento, la del domicilio y la firma
	"kamra.whatsapp.webhook": 4 * MB,
	"kamra.channel_manager.webhook": 1 * MB,
	"kamra_uy.payments.webhook.core_event": 1 * MB,
	"kamra_uy.fiscal.webhook.core_event": 1 * MB,
}


def limit_for(path: str) -> int:
	return LIMITS.get(method_of(path) or "", DEFAULT)


def refusal(request: Request):
	"""La respuesta con que se rechaza la petición sin leerla, o None si pasa."""
	if len(request.environ.get("QUERY_STRING") or "") > QUERY:
		return RequestURITooLarge()
	size = request.content_length
	chunked = size is None and "chunked" in (request.headers.get("Transfer-Encoding") or "").lower()
	limit = limit_for(request.path)
	if _has_key(request):
		limit = max(limit, WITH_KEY)
	if not chunked and (size or 0) <= limit:
		return None
	sid = request.cookies.get("sid")
	if sid and sid != "Guest":
		return None if _live_session(request, sid) else Unauthorized()
	return LengthRequired() if chunked else RequestEntityTooLarge()


def _has_key(request: Request) -> bool:
	scheme, _, key = (request.headers.get("Authorization") or "").partition(" ")
	return scheme.lower() in KEYS and bool(key) and " " not in key


def _live_session(request: Request, sid: str) -> bool:
	"""La sesión existe en la base. Frappe decide después si ha caducado; aquí basta con que no sea inventada. Si no se
	puede mirar (un Host que no es del sitio, la base caída), pasa: Frappe da ese mismo error antes de leer el cuerpo."""
	site = (frappe_app._site or request.headers.get("X-Frappe-Site-Name")
	        or frappe_app.get_site_name(frappe_app.get_request_host(request)))
	try:
		frappe.init(site, sites_path=frappe_app._sites_path, force=True)
		frappe.connect(set_admin_as_user=False)
		return bool(frappe.db.sql("SELECT 1 FROM `tabSessions` WHERE sid = %s AND user != 'Guest'", unquote(sid)))
	except Exception:
		return True
	finally:
		frappe.destroy()


def application(environ, start_response):
	response = refusal(Request(environ)) or frappe_app.application
	return response(environ, start_response)
