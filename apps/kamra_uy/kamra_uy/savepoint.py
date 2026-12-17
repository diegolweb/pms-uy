"""Lo que va detrás de un cobro, una reserva o un check-in (un correo, una nota) va en su savepoint: si falla, se
deshace solo eso (HR-514)."""

from __future__ import annotations

import sys

import frappe
from kamra.lost_race import LOST


def deshaz_hasta(save_point: str) -> None:
	"""Dentro de un `except`: deshace lo hecho desde `save_point`. Si lo que falló es que la base deshizo la transacción
	entera (dos peticiones a la vez), ese punto ya no existe, y lo que se guardaba tampoco: sigue el error, para que se
	repita todo (kamra.lost_race.retry_lost_race, o quien lo asiente). Si se agotó la espera por otra petición, el punto
	sigue ahí, pero el correo se perdería sin que nadie lo supiera: también sigue el error, y quien pulsa lee que no se
	guardó nada (HR-522)."""
	lost = isinstance(sys.exception(), LOST)
	if not isinstance(sys.exception(), frappe.QueryDeadlockError):
		frappe.db.rollback(save_point=save_point)
	if lost:
		raise  # el del `except` de quien llama
