"""Las cuentas de los empleados (D-HR-200): solo la cuenta `Administrator` las gestiona, y un empleado no cambia su
contraseña por ninguna vía, ni desde la pantalla ni llamando al servidor.

Frappe deja a cada uno editar su propia cuenta: la comparte consigo mismo con permiso de escritura (User.share_with_self),
así que con la sesión abierta se podía poner otra contraseña sin saber la anterior. Un gancho `has_permission` no lo corta
(la compartición se mira después), y el User se guarda por muchas puertas: `change_password`, `client.save` y
`set_value`, la API de documentos, el formulario web /update-profile, el Desk. Por eso:

- `guard_user` (hooks.doc_events["User"]) lo mira al guardar, renombrar o borrar la cuenta, venga de donde venga. Lo que
  Kamra guarda por dentro sin tocar la identidad (los papeles de un propietario, la clave de un servicio) sigue igual.
- `update_password` y `reset_password` sustituyen a las de Frappe (hooks.override_whitelisted_methods), que escriben la
  contraseña sin guardar el documento: los enlaces por correo —los de alta, los de reinicio y los de una invitación,
  también los ya enviados— dejan de valer, y la de «cambiar contraseña» queda para `Administrator`.

Las contraseñas se ponen en Ajustes → Personal y acceso (kamra/staff.py). La de `Administrator`, si se olvida, en el
servidor: `bench set-admin-password`, que no pasa por aquí.
"""

import frappe
from frappe import _

# quién es, con qué entra y si entra. Los papeles se quedan fuera: los sincroniza código de Kamra con la sesión de otro
# (kamra/owners.py), y sin `ignore_permissions`, que es como llega todo lo de fuera, no se guarda nada
IDENTITY = ("first_name", "middle_name", "last_name", "email", "username", "enabled", "phone", "mobile_no")


def _administrator() -> bool:
	return frappe.session.user == "Administrator"


def guard_user(doc, method=None, *args, **kwargs) -> None:
	"""before_validate, before_rename y on_trash del User: quien no es `Administrator` no lo renombra, ni lo borra, ni le
	pone contraseña, ni lo guarda desde fuera, ni le cambia la identidad."""
	if _administrator() or frappe.flags.in_install or frappe.flags.in_migrate or frappe.flags.in_patch:
		return
	if method == "before_validate" and doc.flags.ignore_permissions and not doc.get("new_password"):
		before = None if doc.is_new() else doc.get_doc_before_save() or frappe.get_doc("User", doc.name)
		if not before or all(str(before.get(f) or "") == str(doc.get(f) or "") for f in IDENTITY):
			return
	frappe.throw(_("Only the administrator can manage accounts."), frappe.PermissionError)


def no_oauth(doc, method=None, *args, **kwargs) -> None:
	"""before_validate de OAuth Client, OAuth Authorization Code y OAuth Bearer Token: el OAuth de Frappe, cerrado.

	Cualquiera de fuera registraba un programa (frappe.integrations.oauth2.register_client) y, si una persona con la sesión
	abierta pulsaba «Permitir», actuaba como ella, también como `Administrator`; un empleado podía hacerlo consigo mismo. El
	permiso se renueva solo y sigue valiendo tras cambiar la contraseña. Nadie lo usa: el MCP de Kamra tiene el suyo
	(MCP OAuth Grant). Se corta al guardar y no por el nombre de la función: `upload_file` llama a las que no piden
	argumentos sin pasar por override_whitelisted_methods."""
	frappe.throw(_("Not permitted"), frappe.PermissionError)


@frappe.whitelist(methods=["POST"])
def reset_password(user: str | None = None) -> None:
	"""«¿Olvidó su contraseña?»: la misma respuesta para todos, sin mirar si la cuenta existe."""
	frappe.throw(_("Forgot your password? Ask the administrator."), frappe.PermissionError)


@frappe.whitelist(methods=["POST"])
def update_password(new_password: str | None = None, logout_all_sessions: int = 0, key: str | None = None,
                    old_password: str | None = None):
	"""La de Frappe, solo para `Administrator` y con la contraseña anterior. Con un enlace, nunca."""
	if key:
		frappe.throw(_("This link no longer works. Ask the administrator for your password."), frappe.PermissionError)
	if not (_administrator() and new_password and old_password):
		frappe.throw(_("Only the administrator can manage accounts."), frappe.PermissionError)
	from frappe.core.doctype.user.user import update_password as original
	return original(new_password, logout_all_sessions=logout_all_sessions, old_password=old_password)
