"""HR-282 (D-HR-48, 22-11): el fundador aprobó todos los textos, así que en kamra_uy ninguno queda a la espera de su OK.
Los del correo de confirmación llevan cada uno su fuente: «HR-175» los que el correo copia literales de la web
(web/content/*/reservar.md) y «D-HR-48» los nuevos del correo y el aviso del IVA de D-HR-47. Lo que dependía de que
hubiera textos pendientes (las listas del correo y su guarda contra la web) sigue en pie con la lista de los de la web."""

import re
from pathlib import Path

from kamra_uy.notifications import texts

PAQUETE = Path(__file__).resolve().parents[2] / "kamra_uy"
NUEVOS_DEL_CORREO = ("asunto", "saludo", "intro", "horario", "ayuda", "despedida", "pagado_total", "factura",
                     "recibo")

# 23-11, lo pidió el fundador: el correo es el aviso del pago, no un comprobante fiscal; la factura se hace siempre en el
# check-in. «pagado_total» solo sale si se pagó todo (confirmation.render); «factura», siempre.
PAGO_Y_FACTURA = {
	"es": ("Pagaste el total de tu estadía.", "La factura te la entregamos en el check-in."),
	"pt": ("Você pagou o total da sua estadia.", "A fatura é entregue no check-in."),
	"en": ("You have paid the full amount of your stay.", "We will give you the invoice at check-in."),
}


def test_ningun_texto_del_correo_queda_pendiente() -> None:
	assert set(texts.APROBADOS) == set(texts.TEXTOS["es"])
	assert not set(texts.BORRADORES["es"]) & set(texts.TEXTOS["es"]), "un borrador no se mezcla con los aprobados"


# HR-374 (D-HR-44): los textos nuevos de los dos correos nuevos al huésped y el de WhatsApp en pt y en, BORRADORES para
# la tanda de OK del fundador. Hasta su OK no salía ninguno: BORRADORES_OK lo apaga todo. Su página decía «si no dices
# nada, salen así con la versión siguiente» (hub hr43, 27-11, lote 14): encendidos, y la guarda vigila que sigan así.
BORRADORES_HR374 = {"whatsapp", "intro_recepcion", "asunto_cancelada", "cancelada", "intro_cancelada",
                    "numero_cancelacion", "cargo_cancelacion", "ayuda_cancelada", "despedida_cancelada"}


def test_los_textos_de_hr374_estan_en_los_tres_idiomas_y_encendidos_con_su_ok() -> None:
	assert texts.BORRADORES_OK is True, "el fundador dio su OK a la tanda de HR-374 (lote 14): no se vuelven a apagar"
	for idioma in ("es", "pt", "en"):
		assert set(texts.BORRADORES[idioma]) == BORRADORES_HR374, idioma
		assert all(v.strip() for v in texts.BORRADORES[idioma].values()), idioma


def test_los_textos_de_hr400_son_borradores_declarados_en_los_tres_idiomas() -> None:
	# los declara su fichero (BORRADORES_DECLARADOS); no se mezclan con los aprobados y están completos en es, pt y en
	assert "notifications/cambio.py" in BORRADORES_DECLARADOS
	claves = set(texts.CAMBIO["es"])
	assert claves and not claves & set(texts.TEXTOS["es"]), "un borrador no se mezcla con los aprobados"
	for idioma in ("es", "pt", "en"):
		assert set(texts.CAMBIO[idioma]) == claves, idioma
		assert all(v.strip() for v in texts.CAMBIO[idioma].values()), idioma


def test_los_textos_de_hr413_estan_completos_en_los_tres_idiomas_y_fuera_de_los_aprobados() -> None:
	# HR-413 (el fundador, 03-12): el asunto y la entrada del correo del pago y la fila «lo que falta», con su fuente
	# (D-HR-48: no esperan su OK, se listan); aparte de TEXTOS, como CAMBIO
	assert texts.PAGO_FUENTE == "HR-413"
	claves = {"asunto_pago", "intro_pago", "pendiente"}
	assert not claves & set(texts.TEXTOS["es"]), "un texto nuevo no se mezcla con los aprobados"
	for idioma in ("es", "pt", "en"):
		assert set(texts.PAGO[idioma]) == claves, idioma
		assert all(v.strip() for v in texts.PAGO[idioma].values()), idioma
		assert "{importe}" in texts.PAGO[idioma]["intro_pago"] and "{hotel}" in texts.PAGO[idioma]["asunto_pago"], idioma


def test_los_textos_de_hr427_estan_completos_en_los_tres_idiomas_y_fuera_de_los_aprobados() -> None:
	# HR-427 (D-HR-112): el título y la entrada del «pago» al huésped ya alojado, con su fuente (D-HR-48: se listan)
	assert texts.ALOJADO_FUENTE == "HR-427"
	claves = {"titulo_alojado", "intro_alojado"}
	assert not claves & (set(texts.TEXTOS["es"]) | set(texts.PAGO["es"])), "un texto nuevo no se mezcla con los otros"
	for idioma in ("es", "pt", "en"):
		assert set(texts.ALOJADO[idioma]) == claves, idioma
		assert all(v.strip() for v in texts.ALOJADO[idioma].values()), idioma
		assert "{importe}" in texts.ALOJADO[idioma]["intro_alojado"], idioma
		assert "confirm" not in texts.ALOJADO[idioma]["intro_alojado"].lower(), idioma


def test_cada_texto_del_correo_lleva_su_fuente() -> None:
	assert set(texts.FUENTES) == set(texts.TEXTOS["es"])
	assert set(texts.FUENTES.values()) == {"HR-175", "D-HR-48"}
	for clave in (*NUEVOS_DEL_CORREO, "iva"):
		assert texts.FUENTES[clave] == "D-HR-48", clave
	assert {k for k, v in texts.FUENTES.items() if v == "HR-175"} == set(texts.DE_LA_WEB) - {"iva"}


def test_los_de_la_web_siguen_siendo_los_que_el_correo_copia_de_reservar_md() -> None:
	# la guarda literal contra la web vive en kamra_uy/tests/test_confirmation_mail.py; aquí, que la lista no se mezcle
	# con los nuevos del correo
	assert not set(texts.DE_LA_WEB) & set(NUEVOS_DEL_CORREO)
	assert set(texts.DE_LA_WEB) | set(NUEVOS_DEL_CORREO) == set(texts.TEXTOS["es"])


# HR-374 (D-HR-44): solo el fichero que declara los borradores de su tanda; se quita cuando BORRADORES_OK pase a True. En
# los demás, el nombre del interruptor (texts.BORRADORES, texts.BORRADORES_OK) no es una marca: un texto pendiente sí.
# HR-400 (fase 3, D-HR-102): sus textos, texts.CAMBIO, son de verdad borradores para la tanda del fundador antes de
# producción, y cambio.py, el que los envía, lo declara. En producción no sale ninguno mientras las gestiones sigan en
# «Off» en los ajustes del asistente; en dev sí salen (la medida de HR-403). Cuando él los apruebe, texts.CAMBIO pasa a
# los aprobados (TEXTOS, con su fuente) y «notifications/cambio.py» sale de esta exención.
BORRADORES_DECLARADOS = {"notifications/texts.py", "notifications/cambio.py"}
INTERRUPTOR = re.compile(r"\btexts\.BORRADORES(_OK)?\b")
# HR-405: en el conserje, «borrador» es el borrador de respuesta que la IA deja a recepción, no un texto que espere el OK
# del fundador. Se exime SOLO su formato literal (services/conserje/src/turn/turn.ts:539, «: hay un borrador.»), y SOLO
# en el fichero que lo lee (knowledge.py, DRAFT_SUFFIX); cualquier otro «borrador» de ese fichero sigue contando.
BORRADOR_DE_LA_IA = {"conserje/knowledge.py": ": hay un borrador."}


def test_ningun_fichero_de_kamra_uy_marca_un_texto_como_pendiente_del_fundador() -> None:
	marca = re.compile(r"borrador|hasta el OK del fundador|para el OK del fundador|esperan el OK", re.I)
	malos = []
	for f in sorted(PAQUETE.rglob("*")):
		if f.suffix not in (".py", ".md") or "tests" in f.relative_to(PAQUETE).parts:
			continue
		if f.relative_to(PAQUETE).as_posix() in BORRADORES_DECLARADOS:
			continue
		de_la_ia = BORRADOR_DE_LA_IA.get(f.relative_to(PAQUETE).as_posix())
		for n, linea in enumerate(f.read_text(encoding="utf-8").splitlines(), 1):
			if de_la_ia:
				linea = linea.replace(de_la_ia, "")
			if marca.search(INTERRUPTOR.sub("", linea)):
				malos.append(f"{f.relative_to(PAQUETE)}:{n}: {linea.strip()}")
	assert malos == []


def test_el_correo_dice_que_la_factura_se_entrega_en_el_check_in() -> None:
	for idioma, (pagado_total, factura) in PAGO_Y_FACTURA.items():
		assert texts.TEXTOS[idioma]["pagado_total"] == pagado_total, idioma
		assert texts.TEXTOS[idioma]["factura"] == factura, idioma
		assert texts.FUENTES["pagado_total"] == texts.FUENTES["factura"] == "D-HR-48"
