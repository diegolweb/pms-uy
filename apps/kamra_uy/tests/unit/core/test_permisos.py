"""HR-447: la clave de Kamra en core necesita el permiso de cada operación que Kamra llama."""

from __future__ import annotations

import re
from pathlib import Path

from kamra_uy.core import permisos

ROOT = Path(__file__).resolve().parents[5]


def test_dice_que_permisos_faltan_y_de_que_cliente() -> None:
    assert permisos.describe({"scopes": ["read", "payments:write", "fiscal:write"], "client_id": "c1"}) == "ok"
    assert permisos.describe({"scopes": ["payments:write", "read"], "client_id": "c1"}) == "falta c1 fiscal:write"
    assert permisos.describe({"client_id": "c1"}) == "falta c1 fiscal:write,payments:write,read"


def test_son_los_que_pide_core_y_los_que_piden_los_dos_despliegues() -> None:
    contract = (ROOT / "services/core/openapi.yaml").read_text()
    asked = set(re.findall(r"kamraKey: \[['\"]?([a-z:]+)['\"]?\]", contract))
    assert asked == set(permisos.SCOPES)
    for script in ("deploy/prod/lib/prod.sh", "deploy/dev/lib/comun.sh"):
        text = (ROOT / script).read_text()
        assert f"CORE_KEY_SCOPES={','.join(permisos.SCOPES)}\n" in text, script
        assert '--scopes "$CORE_KEY_SCOPES"' in text, script
