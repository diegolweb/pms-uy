"""El latido del programador (HR-21): un trabajo del programador de Frappe escribe la hora en un fichero de la carpeta
del sitio. Lo arranca el programador desde hooks.py (scheduler_events, cron «* * * * *», que Frappe 16 encola una vez
por tick: cada 4 min por defecto) y lo corre un trabajador: si se para cualquiera de los dos, el latido envejece y la
señal `programador` de kamra_uy/health/checks.py se pone roja.

Va a un fichero de la carpeta del sitio (que comparten el backend y el worker) y no a la base ni a la caché: escribir
un valor global en la base en cada tick vaciaría la caché de arranque de todos los usuarios, y la de redis se pierde si
redis se reinicia (una falsa alarma). Fuera de las copias (`bench backup` no lo lleva): tras restaurar, el primer latido
lo vuelve a crear.

Y el latido del vigía de producción (HR-462), igual y en su fichero: `kamra_uy.health.status` apunta cada consulta que
trae el token del vigía; si deja de mirar, envejece, y la señal `vigia` se lo dice al vigilante de fuera.
"""

from __future__ import annotations

import os
from datetime import datetime

import frappe
from frappe.utils import get_datetime, now_datetime

FILE = "kamra_uy_latido"
VIGIA_FILE = "kamra_uy_latido_vigia"


def path() -> str:
	return frappe.get_site_path(FILE)


def vigia_path() -> str:
	return frappe.get_site_path(VIGIA_FILE)


def _write(target: str, value: str) -> None:
	tmp = f"{target}.{os.getpid()}.tmp"
	with open(tmp, "w") as f:
		f.write(value)
	os.replace(tmp, target)


def heartbeat() -> None:
	"""El trabajo de cada minuto: la hora del sitio (la de now_datetime) en el fichero."""
	_write(path(), now_datetime().isoformat())


def vigia_seen() -> None:
	"""El vigía de producción acaba de mirar. Si no se puede apuntar (el disco lleno), el estado contesta igual."""
	try:
		_write(vigia_path(), now_datetime().isoformat())
	except OSError:
		frappe.logger("kamra_uy.health").exception("vigia heartbeat")


def last() -> datetime | None:
	"""La hora del último latido, o None si nunca hubo uno (o el fichero no se entiende)."""
	return _read(path())


def vigia_last() -> datetime | None:
	"""La última vez que miró el vigía de producción, o None si nunca."""
	return _read(vigia_path())


def _read(target: str) -> datetime | None:
	try:
		with open(target) as f:
			return get_datetime(f.read().strip())
	except (OSError, ValueError, TypeError):
		return None
