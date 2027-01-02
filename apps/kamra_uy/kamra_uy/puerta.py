"""La puerta de entrada (HR-469): ninguna petición hace lo que su dirección no dice, ni cuelga el servidor.

Frappe ejecuta el `cmd` de la consulta o del cuerpo ANTES de mirar la dirección (frappe/app.py, `application`), y todas las
barreras (el borde, los alcances de las claves de servicio, los topes) miran la dirección. Y deja llamar por GET a casi
todo lo que escribe: la cookie de la sesión viaja al pulsar un enlace y el control CSRF no mira los GET. Aquí:

- `guard` (hooks.auth_hooks: corre con el usuario ya resuelto, por cookie o por clave, y antes de ejecutar nada):
  0. una dirección con cola (/api/method/f/x) no existe: 404. Frappe ejecuta `f` igual, y las reglas del borde, que miran
     la dirección entera, no la ven. En /api/v2, /method/X/f es la función `f` del módulo de la tabla X: lo mismo.
  1. el `cmd`, solo si es el método de su dirección; si no, 403 sin decir por qué. `PAGE_COMMANDS` son los que manda la
     página /login de Frappe, que siempre publica en «/».
  2. con la sesión del navegador, las funciones de Kamra y de kamra_uy no se llaman por GET: 405. Pasan las lecturas de
     `READS` (las que el panel abre por GET) y las públicas (allow_guest), que cualquiera puede llamar ya sin sesión.
     Las claves de servicio no llevan cookie y siguen usando GET; el panel manda todo lo demás por POST.
  3. sin sesión, los textos que Frappe va a sanear (frappe.is_whitelisted → sanitize_html) no pueden costar más de unos
     30 ms: su expresión regular es cuadrática con «<x<x<x…».
- `login` (hooks.before_login: la entrada ocurre dentro de frappe.auth.LoginManager, antes que los auth_hooks): solo desde
  `LOGIN_PATHS`, las direcciones que el borde limita.
- `take_turn` (hooks.on_login: con la contraseña ya comprobada): dos entradas a la vez con la misma cuenta, de una en una.

El tope de tamaño del cuerpo es de kamra_uy/wsgi.py: Frappe lee el cuerpo entero antes de llamar a ningún gancho.
"""

from __future__ import annotations

import re

import frappe
from werkzeug.exceptions import Forbidden, MethodNotAllowed, NotFound, RequestEntityTooLarge

LOGIN_PATHS = frozenset({"/", "/login", "/api/method/login", "/api/v2/method/login"})
# templates/includes/login/login.js de Frappe: entrar y «entrar con un enlace por correo» (apagado). «Olvidé mi contraseña»
# ya no: la pone el administrador (D-HR-200, kamra_uy/cuentas.py)
PAGE_COMMANDS = frozenset({"login", "frappe.www.login.send_login_link"})

# Lo que el panel pide por GET con la sesión abierta: el token CSRF, los audios y fotos de las conversaciones y la
# plantilla de la lista de huéspedes; las dos lecturas de la factura y las tres de «Enlaces de reserva» (HR-474, HR-529,
# HR-560), que solo admiten GET; y la lectura de un documento de Frappe, que Kamra envuelve (kamra.authz.client_get, 113B).
# Solo leen. Una nueva se añade aquí y en test_puerta.py.
READS = frozenset({
	"frappe.client.get",
	"kamra.api.csrf_token",
	"kamra.api.rooming_list_template",
	"kamra.channel_messages.attachment",
	"kamra.whatsapp.media_file",
	"kamra_uy.booking.enlace.contexto",
	"kamra_uy.booking.enlace.habitaciones",
	"kamra_uy.booking.enlace.importe",
	"kamra_uy.fiscal.api.folio_cfe",
	"kamra_uy.fiscal.api.preview",
})
APPS = frozenset({"kamra", "kamra_uy"})

# «<» × largo, sumado en todos los textos: 8 KB de «<x» dan 33 millones y 25 ms en el servidor (64 KB, 1,2 s).
MAX_SANITIZE_COST = 32_000_000

_METHOD = re.compile(r"^/api/(?:v[12]/)?method/([^/]+)")
# algo detrás del método y de su barra final, que sí vale
_TAIL = re.compile(r"^/api/(?:v[12]/)?method/[^/]*/.", re.DOTALL)
# una función de un documento: /api/v2/document/X/nombre/method/f
_DOC_METHOD = re.compile(r"^/api/v2/document/.+/method/[^/]+/?$")
# los datos con que una función de Frappe ejecuta otra (desk/search.py, desk/treeview.py y model/mapper.py)
_DISPATCH = ("query", "tree_method", "method")


def login(login_manager=None) -> None:
	"""before_login: la contraseña solo se prueba en las direcciones de la entrada."""
	request = getattr(frappe.local, "request", None)
	if request and request.path not in LOGIN_PATHS:
		_note("entrada por otra dirección")
		raise Forbidden()


def take_turn(login_manager) -> None:
	"""on_login: espera a que acabe la otra entrada de la misma cuenta. Frappe apunta en la fila del User cuándo entró; si
	otra la cambió desde la primera lectura de esta petición, MariaDB (innodb_snapshot_isolation) deshace la transacción
	entera, con la sesión recién creada, y la entrada daba un 500. Con la fila tomada en una transacción nueva no hay
	choque; la suelta el commit con que Frappe guarda la sesión. Solo en la entrada con contraseña, donde no hay nada a medias."""
	request = getattr(frappe.local, "request", None)
	if request and request.path in LOGIN_PATHS:
		frappe.db.commit()  # nosemgrep: frappe-manual-commit -- acaba la foto vieja: con ella, tomar la fila ya choca
		frappe.db.get_value("User", login_manager.user, "name", for_update=True)


def guard() -> None:
	"""auth_hooks: las guardas, antes de ejecutar nada."""
	request = getattr(frappe.local, "request", None)
	if not request:
		return
	if _TAIL.match(request.path):
		_note("dirección con cola")
		raise NotFound()
	_check_command(request)
	if request.method in ("GET", "HEAD") and _browser_session():
		_check_read(request)
	if frappe.session.user == "Guest":
		_check_sanitize_cost()


def method_of(path: str) -> str | None:
	"""El método que nombra la dirección (/api/method/x, con /api/v1 y /api/v2), o None."""
	match = _METHOD.match(path or "")
	return match.group(1) if match else None


def _check_command(request) -> None:
	cmd = frappe.form_dict.get("cmd")
	if not cmd or cmd == method_of(request.path):
		return
	if request.method == "POST" and request.path in LOGIN_PATHS and isinstance(cmd, str) and cmd in PAGE_COMMANDS:
		return
	_note(f"cmd ajeno {str(cmd)[:120]!r}")
	raise Forbidden()


def _browser_session() -> bool:
	"""La petición entra con la cookie de una sesión (no con una clave: ahí `login_manager.user` se queda en Guest)."""
	manager = getattr(frappe.local, "login_manager", None)
	return bool(manager) and (manager.user or "Guest") != "Guest"


def _check_read(request) -> None:
	if not request.path.startswith("/api/"):
		return
	form, method = frappe.form_dict, method_of(request.path)
	runs_doc = ("run_method" in form or _DOC_METHOD.match(request.path)
	            or (method or "").rsplit(".", 1)[-1] == "run_doc_method")
	names = [method, *(form.get(key) for key in _DISPATCH)]
	if runs_doc or not all(_readable(name) for name in names if isinstance(name, str)):
		_note("GET con sesión")
		raise MethodNotAllowed(valid_methods=["POST"])


def _readable(name: str) -> bool:
	"""False si es una función de Kamra o de kamra_uy que no se abre por GET. Lo que no existe lo contesta Frappe."""
	if name in READS:
		return True
	try:
		fn = frappe.get_attr(frappe.override_whitelisted_method(name))
	except Exception:
		return True
	if (getattr(fn, "__module__", None) or "").split(".")[0] not in APPS:
		return True
	return fn in frappe.guest_methods


def _check_sanitize_cost() -> None:
	cost = sum(v.count("<") * len(v) for v in frappe.form_dict.values() if isinstance(v, str))
	if cost > MAX_SANITIZE_COST:
		_note("texto que cuelga el saneado")
		raise RequestEntityTooLarge()


def _note(what: str) -> None:
	"""Al registro logs/kamra_uy.puerta.log (nivel error: Frappe no guarda menos en producción). Sin datos de la petición
	salvo la dirección: ni la consulta ni el cuerpo, que pueden traer un token o una contraseña."""
	request = frappe.local.request
	frappe.logger("kamra_uy.puerta").error(
		f"{what}: {request.method} {request.path[:200]!r} ip={getattr(frappe.local, 'request_ip', None)} "
		f"usuario={getattr(getattr(frappe.local, 'session', None), 'user', None)}")
