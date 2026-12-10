"""HR-454: ningún correo que ya estaba en «Error» sale ahora.

`kamra_uy.notifications.cola.reintenta` vuelve a intentar los correos que Frappe abandonó. Los que ya estaban en «Error» al
llegar esto al sitio se quedan como están (`cola.VIEJO`): ni se intentan, ni suenan en la campana, ni cuentan para el
vigía. Va en [post_model_sync] de patches.txt, que corre antes de que el programador arranque con el código nuevo.
"""

from __future__ import annotations

import frappe

from kamra_uy.notifications import cola


def execute() -> None:
	frappe.db.set_value("Email Queue", {"status": "Error"}, "retry", cola.VIEJO, update_modified=False)
