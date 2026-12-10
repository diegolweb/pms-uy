"""Los trabajos diarios de Kamra que revientan (HR-454, K-5): la señal «trabajos» del vigía.

Frappe no escribe nada cuando un trabajo programado falla si su Scheduled Job Type no lleva registro (`create_log`, a 0 en
los de tipo cron): figura como hecho. `ensure_logs` (after_install y after_migrate) lo enciende en los diarios y semanales de
Kamra y de kamra_uy, unas filas al día en Scheduled Job Log, que Frappe limpia solo. Los de cada pocos minutos no: los cubren
sus propias señales (revisiones, ari, correo, programador).

Al fallar uno, Frappe guarda ahí la traza con el texto del error (y, en modo desarrollador, las variables): puede nombrar a
un huésped. `sin_datos_personales` deja dónde falló y el tipo del error, antes de que Frappe lo confirme (HR-21).
"""

from __future__ import annotations

import re
import sys

import frappe
from frappe.utils import add_to_date, get_datetime

APPS = ("kamra.", "kamra_uy.")
DIARIO = re.compile(r"^[\d,]+ [\d,]+ \* \* (\*|[\d,-]+)$")
FRECUENCIAS = ("Daily", "Daily Long", "Daily Maintenance", "Weekly", "Weekly Long")
SEMANALES = ("Weekly", "Weekly Long")
A_MEDIAS_HORAS = 2  # uno que empezó y no acabó (el trabajador murió)


def _diarios() -> list:
	filas = frappe.get_all("Scheduled Job Type", filters={"stopped": 0},
	                       fields=["name", "method", "frequency", "cron_format", "create_log"])
	return [f for f in filas if (f.method or "").startswith(APPS)
	        and (f.frequency in FRECUENCIAS or (f.frequency == "Cron" and DIARIO.match(f.cron_format or "")))]


def ensure_logs() -> None:
	"""Enciende el registro de los diarios. Idempotente."""
	for f in _diarios():
		if not f.create_log:
			frappe.db.set_value("Scheduled Job Type", f.name, "create_log", 1, update_modified=False)


def sin_datos_personales(doc, method=None) -> None:
	"""on_change de Scheduled Job Log (Frappe lo escribe con `db_set`, dentro del `except`): la traza de los de Kamra, sin
	el texto de los errores ni las variables, y sin los mensajes de depuración."""
	if not (doc.details or doc.debug_log):
		return
	if not (frappe.db.get_value("Scheduled Job Type", doc.scheduled_job_type, "method") or "").startswith(APPS):
		return
	from kamra.privacy import withheld_traceback

	error = sys.exc_info()[1]
	limpio = {"details": withheld_traceback(error) if doc.details and error else None, "debug_log": None}
	doc.update(limpio)
	frappe.db.set_value(doc.doctype, doc.name, limpio, update_modified=False)


def _es_semanal(f) -> bool:
	return f.frequency in SEMANALES or (f.frequency == "Cron" and not (f.cron_format or "").endswith("* * *"))


def problemas(now, horas: int) -> list[str]:
	"""Los métodos que fallaron la última vez, se quedaron a medias o, los diarios, llevan más de `horas` sin acabar bien."""
	malos = []
	for f in _diarios():
		logs = frappe.get_all("Scheduled Job Log", filters={"scheduled_job_type": f.name}, fields=["status", "creation"],
		                      order_by="creation desc", limit=10)
		if not logs:
			continue  # recién encendido: todavía no le tocó
		ultimo = logs[0]
		bien = next((x for x in logs if x.status == "Complete"), None)
		a_medias = ultimo.status != "Complete" and get_datetime(ultimo.creation) < add_to_date(now, hours=-A_MEDIAS_HORAS)
		viejo = not _es_semanal(f) and bien and get_datetime(bien.creation) < add_to_date(now, hours=-horas)
		if ultimo.status == "Failed" or a_medias or viejo:
			malos.append(f.method)
	return sorted(malos)
