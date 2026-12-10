"""Si los cobros por Mercado Pago están saliendo (HR-454, K-3): lo lee la señal «cobros» del vigía.

Con Mercado Pago caído, la cuenta bloqueada o la clave cambiada, la web no puede cobrar y cada huésped deja uno o dos
errores: con pocas reservas al día nunca se llega a los 5 por hora de la señal «errores» y podía durar días. Aquí se
cuentan los intentos seguidos que no salieron (crear el enlace, cobrar la tarjeta o el saldo) porque Mercado Pago o core no
contestaron; el primero que sale lo pone a cero. Una tarjeta rechazada no cuenta: Mercado Pago contestó. Va en la caché
(`TTL` desde el último fallo): una petición que falla deshace lo que escribe en la base.
"""

from __future__ import annotations

from contextlib import contextmanager

import frappe
from frappe.utils import now_datetime

from kamra_uy.core.client import CoreError

KEY = "kamra_uy:cobros:fallos"
TTL = 6 * 3600


@contextmanager
def intento():
	"""Un cobro que se pide a core: si no contesta, cuenta; si contesta (también que no), los cobros funcionan."""
	try:
		yield
	except CoreError as e:
		if e.status is None or e.status >= 500:
			_apunta()
		else:
			frappe.cache.delete_value(KEY)
		raise
	frappe.cache.delete_value(KEY)


def _apunta() -> None:
	visto = fallos()
	frappe.cache.set_value(KEY, {"n": visto["n"] + 1, "desde": visto["desde"] or str(now_datetime())}, expires_in_sec=TTL)


def fallos() -> dict:
	"""{"n": intentos seguidos que no salieron, "desde": el primero (o None)}."""
	# sin la copia de frappe.local, que no caduca
	return frappe.cache.get_value(KEY, use_local_cache=False) or {"n": 0, "desde": None}
