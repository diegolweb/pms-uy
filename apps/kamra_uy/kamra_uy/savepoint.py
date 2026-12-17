"""Lo que va detrás de un cobro, una reserva o un check-in (un correo, una nota) va en su savepoint: si falla, se
deshace solo eso (HR-514)."""

from __future__ import annotations

import sys

import frappe


def deshaz_hasta(save_point: str) -> None:
	"""Dentro de un `except`: deshace lo hecho desde `save_point`. Si lo que falló es que la base deshizo la transacción
	entera (dos peticiones a la vez), ese punto ya no existe, y lo que se guardaba tampoco: sigue el error, para que se
	repita todo (kamra.lost_race.retry_lost_race, o quien lo asiente)."""
	if isinstance(sys.exception(), frappe.QueryDeadlockError):
		raise  # el del `except` de quien llama
	frappe.db.rollback(save_point=save_point)
