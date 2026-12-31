"""El cableado del conector fiscal (HR-28), leído sin ejecutar nada: ganchos de hooks.py, módulo «Fiscal» y doctype."""

import ast
import json
from pathlib import Path

PACKAGE = Path(__file__).resolve().parents[3] / "kamra_uy"


def _hooks() -> dict:
    values = {}
    for node in ast.parse((PACKAGE / "hooks.py").read_text()).body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            values[node.targets[0].id] = ast.literal_eval(node.value)
    return values


def _defined(dotted: str) -> bool:
    module, _, func = dotted.rpartition(".")
    source = PACKAGE.parent / (module.replace(".", "/") + ".py")
    tree = ast.parse(source.read_text())
    return any(isinstance(n, ast.FunctionDef) and n.name == func for n in tree.body)


def _flat(value) -> list[str]:
    return value if isinstance(value, list) else [value]


def test_the_cash_invoice_expects_the_two_documents_core_asks_for() -> None:
    """El modal de «Generar factura» dice cuántas facturas salen con una copia de las reglas de core (HR-500)."""
    rules = (PACKAGE.parents[2] / "services/core/config/cfe.uy.yaml").read_text().splitlines()
    module = ast.parse((PACKAGE / "caja/factura.py").read_text())
    copies = {t.id: n.value.value for n in module.body if isinstance(n, ast.Assign)
              and isinstance(n.value, ast.Constant) for t in n.targets if isinstance(t, ast.Name)}
    assert f"exempt_mix: {copies['EXEMPT_MIX']}" in rules
    assert f"export_consumer: {copies['EXPORT_CONSUMER_TYPE']}" in rules
    assert "export_mix: single" in rules


def test_the_booking_iva_copies_that_a_rut_is_never_an_export_in_core() -> None:
    """HR-269 (D-HR-179): `pure/uy_tax.booking_room_rate` cobra el IVA a una empresa con RUT uruguayo aunque el huésped
    no resida, porque en core las seis reglas de no residente piden `buyer: [consumer]` (la empresa cae en las de
    residente). Si core cambia eso, esta copia cambia con él."""
    rules = (PACKAGE.parents[2] / "services/core/config/iva-rules.uy.yaml").read_text().split("\n  - id: ")[1:]
    when = {block.split("\n", 1)[0]: next((ln.strip() for ln in block.splitlines() if ln.strip().startswith("when:")), "")
            for block in rules}
    non_resident = {rid: w for rid, w in when.items() if "residency: non_resident" in w}
    assert sorted(non_resident) == sorted(
        ["no_residente", "no_residente_cuenta", "no_residente_sin_documento", "no_residente_sin_documento_cuenta",
         "no_residente_hotel_no_inscripto", "no_residente_hotel_no_inscripto_cuenta"])
    assert all(w.startswith("when: {buyer: [consumer], ") for w in non_resident.values()), non_resident
    source = (PACKAGE / "pure/uy_tax.py").read_text()
    assert "if declared == NON_RESIDENT and not buyer_has_rut:" in source


def test_check_in_closing_voiding_and_guest_changes_are_hooked() -> None:
    events = _hooks()["doc_events"]
    assert "kamra_uy.fiscal.events.on_reservation_validate" in _flat(events["Reservation"]["validate"])
    assert "kamra_uy.fiscal.events.on_reservation_update" in _flat(events["Reservation"]["on_update"])
    folio = _flat(events["Folio"]["on_update"])
    assert folio[0] == "kamra_uy.fiscal.events.on_folio_update"
    assert "kamra_uy.fiscal.forfeit.on_folio_update" in folio
    assert "kamra_uy.receipts.issue.on_folio_update" in folio
    assert _flat(events["Cancelled Invoice"]["after_insert"]) == ["kamra_uy.fiscal.events.on_invoice_cancelled"]
    assert _flat(events["Guest"]["on_update"]) == ["kamra_uy.fiscal.events.on_guest_update",
                                                    "kamra_uy.fiscal.forfeit.on_guest_update"]
    # HR-347: la seña retenida, al cancelar (el no-show de la auditoría llega por el folio)
    assert "kamra_uy.fiscal.forfeit.on_reservation_update" in _flat(events["Reservation"]["on_update"])


def test_the_sweep_has_who_starts_it() -> None:
    assert _hooks()["scheduler_events"]["cron"]["*/5 * * * *"] == ["kamra_uy.fiscal.sync.sweep",
                                                                  "kamra_uy.fiscal.forfeit.sweep",
                                                                  "kamra_uy.receipts.issue.sweep",
                                                                  # HR-558: guarda la cotización del BCU del día antes
                                                                  # de que la pida un convertidor (≤ 5 min tras el cambio)
                                                                  "kamra_uy.fiscal.fx.warm",
                                                                  # 85B: el agradecimiento tras la salida
                                                                  "kamra_uy.notifications.gracias.sweep",
                                                                  # 101B: la factura, por correo
                                                                  "kamra_uy.fiscal.envio.sweep"]


def test_every_hooked_handler_exists() -> None:
    hooks = _hooks()
    handlers = [h for dt in hooks["doc_events"].values() for v in dt.values() for h in _flat(v)]
    handlers += [h for jobs in hooks["scheduler_events"]["cron"].values() for h in jobs]
    missing = [h for h in handlers if not _defined(h)]
    assert missing == []


def test_the_uy_cfe_doctype_lives_in_the_fiscal_module() -> None:
    doc = json.loads((PACKAGE / "fiscal" / "doctype" / "uy_cfe" / "uy_cfe.json").read_text())
    assert doc["name"] == "UY CFE" and doc["module"] == "Fiscal"
    assert "Fiscal" in (PACKAGE / "modules.txt").read_text().splitlines()
    for path in ("fiscal/__init__.py", "fiscal/doctype/__init__.py", "fiscal/doctype/uy_cfe/__init__.py"):
        assert (PACKAGE / path).is_file(), path
    fields = {f["fieldname"]: f for f in doc["fields"]}
    assert fields["core_cfe_id"]["unique"] == 1
    assert set(fields["status"]["options"].split("\n")) == {"Pending", "Queued", "Sent", "Done", "Not needed",
                                                          "Needs attention"}
    assert all(f.get("read_only") for f in doc["fields"] if f["fieldtype"] not in ("Section Break", "Column Break"))


def test_the_webhook_route_is_the_one_core_calls() -> None:
    openapi = (PACKAGE.parents[2] / "services" / "core" / "openapi.yaml").read_text()
    assert "x-hr-target-path: /api/method/kamra_uy.fiscal.webhook.core_event" in openapi
    assert _defined("kamra_uy.fiscal.webhook.core_event")


def test_kamra_waits_for_core_longer_than_core_holds_a_new_cfe() -> None:
    """HR-554: core retiene la respuesta de un CFE nuevo hasta dos llamadas al proveedor de `inline_timeout_ms` cada
    una (pedir el número y mandarlo). Si Kamra cortara antes, su reintento iría con la primera en curso (409)."""
    rules = (PACKAGE.parents[2] / "services/core/config/cfe.uy.yaml").read_text().splitlines()
    (line,) = [ln for ln in rules if ln.strip().startswith("inline_timeout_ms:")]
    inline_ms = int(line.split(":", 1)[1].split("#")[0])
    module = ast.parse((PACKAGE / "fiscal/connector.py").read_text())
    copies = {t.id: n.value.value for n in module.body if isinstance(n, ast.Assign)
              and isinstance(n.value, ast.Constant) for t in n.targets if isinstance(t, ast.Name)}
    assert copies["CFE_SEND_TIMEOUT"] * 1000 > 2 * inline_ms
    assert copies["CFE_WAIT"] > copies["CFE_POLL"] > 0
