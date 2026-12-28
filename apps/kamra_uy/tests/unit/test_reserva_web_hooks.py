"""El cableado de la reserva en línea en hooks.py (sin frappe): la residencia y el IVA al reservar (HR-266, D-HR-47), y
que de la fecha de apertura y el cierre de ventas antes de abrir (HR-263 y HR-264) no quede nada (HR-275, D-HR-49: «YO
decido las fechas»; «Quítalo del todo, no lo quiero en el código»).

Lo único que puede nombrar la apertura es el patch que la borra de la base (kamra_uy/patches/v1_0/quita_apertura.py).
"""

from __future__ import annotations

import ast
import importlib.util
import re
from pathlib import Path

import pytest

PACKAGE = Path(__file__).resolve().parents[2] / "kamra_uy"
REPO = PACKAGE.parents[2]
PATCH = "kamra_uy.patches.v1_0.quita_apertura"


def _hooks() -> dict[str, object]:
    tree = ast.parse((PACKAGE / "hooks.py").read_text())
    return {node.targets[0].id: ast.literal_eval(node.value) for node in tree.body
            if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name)}


def _flat(value) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [s for v in value.values() for s in _flat(v)]
    if isinstance(value, (list, tuple)):
        return [s for v in value for s in _flat(v)]
    return []


# --- la residencia y el IVA al reservar (HR-266) -------------------------------------------------------------------

def test_book_y_su_estado_pasan_por_la_residencia() -> None:
    # HR-275: la vitrina vuelve a ser la de Kamra tal cual; book pide la residencia en Uruguay y el estado de la reserva
    # lleva el desglose del IVA que se cobró al reservar; HR-337: la búsqueda es la de Kamra con su presupuesto por coste
    assert _hooks()["override_whitelisted_methods"] == {
        # D-HR-200: las contraseñas las pone el administrador.
        "frappe.core.doctype.user.user.reset_password": "kamra_uy.cuentas.reset_password",
        "frappe.core.doctype.user.user.update_password": "kamra_uy.cuentas.update_password",
        "kamra.public_api.book": "kamra_uy.booking.residence.book",
        "kamra.public_api.booking_status": "kamra_uy.booking.residence.booking_status",
        "kamra.public_api.search_stay": "kamra_uy.booking.stay_search.search_stay",
        # HR-524: varias habitaciones en una reserva web, con su presupuesto y la residencia, como las de una.
        "kamra.public_api.search_rooms": "kamra_uy.booking.stay_search.search_rooms",
        "kamra.public_api.book_rooms": "kamra_uy.booking.residence.book_rooms",
        "kamra.public_api.hosting_enquiry": "kamra_uy.closed.hosting_enquiry",
        # HR-470: la clave de API personal que no caduca, cerrada.
        "kamra.api.my_connector_credentials": "kamra_uy.closed.my_connector_credentials",
        # HR-377: la web comprueba un vale (cupón) antes de reservar.
        "kamra.public_api.check_voucher": "kamra_uy.booking.voucher.check_voucher",
        # HR-413: el pago que registra recepción, y su correo al huésped.
        "kamra.api.record_advance": "kamra_uy.notifications.pago.record_advance",
        "kamra.api.add_folio_payment": "kamra_uy.notifications.pago.add_folio_payment",
        # HR-454: quien llega sin reserva y paga en el mostrador.
        "kamra.api.walk_in": "kamra_uy.notifications.pago.walk_in",
        # HR-419: «Enviar por correo» del enlace de pago, con la marca.
        "kamra.api.email_payment_link": "kamra_uy.notifications.enlace.email_payment_link",
        # HR-430: el correo con que recepción inicia una conversación, con la marca.
        "kamra.guest_contact.start_email": "kamra_uy.notifications.contacto.start_email",
        # HR-473: «Enviar información de la reserva», con la marca y las cifras de la cuenta.
        "kamra.api.email_booking_summary": "kamra_uy.notifications.resumen.email_booking_summary",
        # HR-476: «Reenviar confirmación de pago», el correo «pago» de su último cobro, con la marca.
        "kamra.payment_receipt.email_payment_receipt": "kamra_uy.notifications.reenvio.email_payment_receipt",
    }


@pytest.mark.parametrize("cerrada", ["kamra.public_api.hosting_enquiry", "kamra.api.my_connector_credentials"])
def test_lo_que_el_hotel_cierra_queda_cerrado_por_todas_las_vias(cerrada: str) -> None:
    # HR-374: el borde niega su ruta, pero el `cmd` de Frappe la alcanza por cualquier ruta; su sustituta existe y NO
    # está en la lista blanca, así que Frappe contesta 403 sin ejecutarla.
    target = _hooks()["override_whitelisted_methods"][cerrada]
    module, name = target.rsplit(".", 1)
    tree = ast.parse((PACKAGE.parent / Path(*module.split("."))).with_suffix(".py").read_text())
    funcs = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}
    assert name in funcs, target
    assert not [d for d in funcs[name].decorator_list if "whitelist" in ast.unparse(d)], f"{target} no puede ser pública"


def test_la_reserva_web_guarda_su_idioma_y_lo_declarado_al_crearse() -> None:
    assert _hooks()["doc_events"]["Reservation"]["before_insert"] == [
        "kamra_uy.notifications.confirmation.remember_language",
        "kamra_uy.booking.residence.remember_declaration",
        "kamra_uy.booking.enlace.apunta_oferta",  # HR-561: la reserva con el precio de un enlace
    ]


def test_los_campos_se_crean_al_instalar_y_en_cada_migrate() -> None:
    hooks = _hooks()
    # HR-447: cada despliegue deja la copia del documento guardada con la factura
    assert "kamra_uy.fiscal.retention.keep_documents" in hooks["after_migrate"]
    for hook in ("after_install", "after_migrate"):
        assert [h for h in hooks[hook] if h.endswith((".ensure_fields", ".ensure_logs"))] == ["kamra_uy.notifications.confirmation.ensure_fields",
                               "kamra_uy.booking.residence.ensure_fields",
                               "kamra_uy.contact.form.ensure_fields",  # HR-314: el destinatario de la web
                               "kamra_uy.payments.payer.ensure_fields",  # HR-360: quien pagó
                               "kamra_uy.payments.link_page.ensure_fields",  # HR-427: el correo de quien paga
                               "kamra_uy.fiscal.agency.ensure_fields",  # HR-236: la agencia del MINTUR
                               "kamra_uy.notifications.cancelada.ensure_fields",  # HR-374: el aviso de cancelación
                               "kamra_uy.booking.enlace.ensure_fields",  # HR-561: la reserva con el precio de un enlace
                               "kamra_uy.notifications.gracias.ensure_fields",  # 85B: el agradecimiento tras la salida
                               "kamra_uy.health.trabajos.ensure_logs"], hook  # HR-454: el registro de los diarios


def test_las_consultas_de_la_web_salen_de_la_cola_cada_hora() -> None:
    # HR-314: kamra_uy/contact/form.py borra las consultas ya enviadas (y las no enviadas a los 7 días)
    assert _hooks()["scheduler_events"]["hourly"] == ["kamra_uy.contact.form.purge"]


def test_el_iva_de_lo_declarado_va_antes_que_el_del_check_in() -> None:
    # la reserva con residencia declarada lleva el IVA de cada noche desde que se crea; en el check-in manda core
    # (fiscal.events) y, después de guardar, residence apunta en la cuenta la diferencia si el documento no coincide
    # HR-304: antes de todo, en Uruguay el check-in no se hace sin la residencia (require_at_check_in)
    events = _hooks()["doc_events"]["Reservation"]
    assert events["validate"] == ["kamra_uy.booking.residence.require_at_check_in",
                                  "kamra_uy.booking.residence.on_reservation_validate",
                                  "kamra_uy.fiscal.events.on_reservation_validate",
                                  # HR-524D: y, de una reserva web de varias, cómo estaba antes de cancelar o cambiar una
                                  "kamra_uy.notifications.grupo_cambio.on_reservation_validate"]
    # el último, el de Caja Mayor (HR-508): solo actúa al salir una habitación de un grupo
    assert events["on_update"][-2:] == ["kamra_uy.booking.residence.on_reservation_update",
                                        "kamra_uy.caja.saldo.on_reservation_update"]


# --- sin apertura ni cierre de ventas (HR-275) ---------------------------------------------------------------------

def test_ningun_hook_nombra_la_apertura_ni_el_cierre_de_ventas() -> None:
    hooks = _hooks()
    nombres = [s for v in hooks.values() for s in _flat(v)]
    assert [s for s in nombres if re.search(r"opening|stop_sell", s)] == []
    # HR-386: en Property solo el envío de la retención de mensajes al conserje
    assert _flat(hooks["doc_events"].get("Property", {})) in ([], ["kamra_uy.conserje.outbox.on_property_update"])
    assert "Channel Restriction" not in hooks["doc_events"]


def test_los_modulos_de_la_apertura_ya_no_existen() -> None:
    for modulo in ("booking/opening.py", "booking/stop_sell.py", "pure/opening.py",
                   "booking/tests/test_opening.py", "booking/tests/test_stop_sell.py"):
        assert not (PACKAGE / modulo).exists(), modulo


# lo que dejaron HR-263 y HR-264: el campo, el error del guardián, la fila del cierre, la regla de la web y su texto
RASTRO = re.compile(r"uy_opening_date|BeforeOpening|UY-APERTURA|aperturaFutura|fechas\.apertura|booking\.opening"
                    r"|booking\.stop_sell|pure\.opening|antes_de_abrir")
DONDE = ["apps/kamra_uy/kamra_uy", "apps/kamra_uy/tests", "web/src", "web/content", "web/tests", "web/scripts",
         "tests/e2e", "deploy/dev"]
SALVO = {Path(__file__).resolve(), PACKAGE / "patches" / "v1_0" / "quita_apertura.py",
         PACKAGE / "patches" / "v1_0" / "tests" / "test_quita_apertura.py"}


def test_no_queda_rastro_de_la_apertura_en_el_codigo() -> None:
    restos = []
    for base in DONDE:
        for f in (REPO / base).rglob("*"):
            if not f.is_file() or f.resolve() in SALVO or "__pycache__" in f.parts or "node_modules" in f.parts:
                continue
            try:
                texto = f.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                continue
            restos += [f"{f.relative_to(REPO)}:{n}" for n, linea in enumerate(texto.splitlines(), 1)
                       if RASTRO.search(linea)]
    assert restos == []


def test_los_correos_que_fallan_se_reintentan_y_los_viejos_no() -> None:
    # HR-454: kamra_uy/notifications/cola.py; el parche deja fuera los que ya estaban en «Error»
    assert _hooks()["scheduler_events"]["cron"]["*/30 * * * *"] == ["kamra_uy.notifications.cola.reintenta"]
    lineas = [ln.strip() for ln in (PACKAGE / "patches.txt").read_text().splitlines()]
    assert lineas.index("kamra_uy.patches.v1_0.correos_viejos_en_error") > lineas.index("[post_model_sync]")


def test_los_e2e_de_la_apertura_ya_no_existen() -> None:
    for check in ("hr263-apertura.sh", "hr264-plataformas-apertura.sh"):
        assert not (REPO / "tests" / "e2e" / "checks" / check).exists(), check


# --- el patch que la borra de la base --------------------------------------------------------------------------------

def test_el_patch_que_la_borra_de_la_base_va_tras_migrar_los_doctypes() -> None:
    lineas = [ln.strip() for ln in (PACKAGE / "patches.txt").read_text().splitlines()]
    assert PATCH in lineas
    assert lineas.index(PATCH) > lineas.index("[post_model_sync]")
    fuente = (PACKAGE / "patches" / "v1_0" / "quita_apertura.py").read_text()
    assert "def execute(" in fuente
    assert (PACKAGE / "patches" / "v1_0" / "__init__.py").exists()


def test_el_patch_nombra_lo_que_borra() -> None:
    # sin frappe no se importa: se lee
    tree = ast.parse((PACKAGE / "patches" / "v1_0" / "quita_apertura.py").read_text())
    valores = {node.targets[0].id: ast.literal_eval(node.value) for node in tree.body
               if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name)
               and isinstance(node.value, ast.Constant)}
    assert valores["CUSTOM_FIELD"] == "Property-uy_opening_date"
    assert valores["PREFIX"] == "UY-APERTURA-"


def test_ningun_modulo_de_kamra_uy_importa_lo_quitado() -> None:
    # los nombres de módulo que importa cada .py del paquete (sin importarlos: piden frappe)
    malos = []
    for f in PACKAGE.rglob("*.py"):
        if f.resolve() in SALVO:
            continue
        for node in ast.walk(ast.parse(f.read_text())):
            nombres = ([a.name for a in node.names] if isinstance(node, ast.Import)
                       else [f"{node.module}.{a.name}" for a in node.names] if isinstance(node, ast.ImportFrom) and node.module
                       else [])
            malos += [f"{f.relative_to(PACKAGE)}: {n}" for n in nombres if re.search(r"\b(opening|stop_sell)\b", n)]
    assert malos == []
    assert importlib.util.find_spec("kamra_uy.pure.opening") is None
