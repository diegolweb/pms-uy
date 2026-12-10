"""Monitoreo y alertas de Kamra (HR-21).

- `status` (/api/method/kamra_uy.health.status, GET, abierto): el estado de cada señal (checks.py). Sin más, solo
  ok/fail/off por señal, para un monitor externo; con la cabecera X-HR-Health-Token igual a `hr_health_token` de
  site_config.json (o con sesión de System Manager), también el detalle de cada una.
- beat.py: el latido del programador (cada minuto, desde hooks.py) y el del vigía (cada vez que mira, HR-462).
- sentry.py y scrub.py: los errores a Sentry sin datos personales.
- vigia.py: quien mira todo esto desde fuera y avisa (correo, WhatsApp, Slack); corre fuera de Kamra
  (deploy/monitoring).
"""

import frappe

from kamra_uy.health import beat, checks


@frappe.whitelist(allow_guest=True, methods=["GET"])
def status() -> dict:
	if checks.has_token():
		beat.vigia_seen()  # HR-462: si el vigía deja de mirar, la señal `vigia` se lo dice al vigilante de fuera
	full = checks.cached_report()
	return full if checks.may_see_details() else checks.public_view(full)
