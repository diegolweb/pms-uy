"""La hoja impresa de un comprobante fiscal emitido por Gsoft (72C), sin frappe: la pinta www/factura.py.

Lo que lleva y dónde lo manda la DGI («Formato de los CFE» v25-2, «Formato de la representación impresa», y Preguntas
Frecuentes v22, §8). Los datos son los del comprobante emitido, que da core (`getCfePrint`): aquí no se calcula nada.

- A4 (caben 21,6 × 35,6 cm), con 10 mm de borde (mínimo 5). Las mayúsculas y los números, de 2 mm o más (`.hoja`, 8,6 pt);
  de 3 mm o más, lo que la DGI pide así (`.g`, 12,6 pt): RUC, tipo, serie, número y forma de pago, los recuadros y la adenda.
- Varias hojas: en cada una, el emisor, el comprobante, el receptor, el sello y «Página 1 de 2»; los totales no se parten y
  van, con el resto del pie, en la última. Las hojas las reparte `_paginas` y no el navegador: así salen igual en todos.
- El sello: el QR de 28 × 28 mm (entre 22 y 30) con 4 mm libres alrededor (entre 3 y 5), abajo a la izquierda.
"""

from __future__ import annotations

from datetime import date
from html import escape
from io import BytesIO

from kamra_uy.fiscal.model import dec

# Tabla A del formato, con sus nombres
TIPOS = {
	101: "e-Ticket", 102: "Nota de Crédito de e-Ticket", 111: "e-Factura", 112: "Nota de Crédito de e-Factura",
	121: "e-Factura Exportación", 122: "Nota de Crédito de e-Factura Exportación",
}
E_TICKET = (101, 102)
ENTRE_CONTRIBUYENTES = (111, 112)
DOCUMENTOS = {1: "NIE", 2: "RUC", 3: "C.I.", 4: "Documento", 5: "Pasaporte", 6: "DNI", 7: "NIFE"}
MONEDAS = {"USD": "Dólares (USD)", "UYU": "Pesos uruguayos (UYU)"}
DGI = "www.dgi.gub.uy"

# El alto de cada pieza, en mm: lo que cabe entre el receptor y el pie, y lo que ocupa cada bloque (con holgura)
CUERPO = 146
FILA, RENGLON = 6.6, 4.4
CABECERA_TABLA = 8
TOTAL, MARGEN_TOTALES = 6.2, 6
ADENDA, MARGEN_ADENDA = 6.4, 17
LETRAS_CONCEPTO, LETRAS_ADENDA, LETRAS_RECEPTOR = 56, 72, 46
RENGLON_RECEPTOR = 4.8


def numero(valor) -> str:
	"""«1.234,50»: siempre con dos decimales."""
	return f"{dec(valor):,.2f}".translate(str.maketrans(",.", ".,"))


def cantidad(valor) -> str:
	return format(dec(valor).normalize(), "f").replace(".", ",")


def dia(valor: str) -> str:
	return date.fromisoformat(valor[:10]).strftime("%d/%m/%Y")


def qr_svg(texto: str) -> str:
	"""El QR de `texto`, exacto, como SVG sin margen (el blanco de alrededor lo pone la hoja)."""
	import pyqrcode

	out = BytesIO()
	pyqrcode.create(texto, error="M", mode="binary").svg(out, scale=1, quiet_zone=0, xmldecl=False, omithw=True)
	return out.getvalue().decode()


def _e(valor) -> str:
	return escape(str(valor or "").strip())


def _lugar(*partes) -> str:
	return ", ".join(_e(p) for p in partes if str(p or "").strip())


def _emisor(d: dict, logo: str, domicilio: str) -> str:
	e = d["emitter"]
	donde = [_e(e["address"]), _lugar(e.get("city"), e.get("department"))] if e.get("address") else [_e(domicilio)]
	return (f'<div class="emisor">{logo}<p class="nombre">{_e(e["name"])}</p>'
	        + (f"<p>{_e(e['trade_name'])}</p>" if e.get("trade_name") else "")
	        + "".join(f"<p>{linea}</p>" for linea in donde if linea) + "</div>")


def _comprobante(d: dict) -> str:
	return (f'<div class="comprobante g"><p>RUC {_e(d["emitter"]["rut"])}</p><p class="tipo">{TIPOS[d["type_code"]]}</p>'
	        f'<p>Serie {_e(d["serie"])} N.º {_e(d["number"])}</p>'
	        f'<p>{"Contado" if d["payment_form"] == "cash" else "Crédito"}</p></div>')


def _receptor(d: dict) -> tuple[str, float]:
	"""El receptor y lo que crece, en mm, si su nombre o su domicilio no caben en los tres renglones de siempre."""
	r = d.get("receiver") or {}
	tipo = d["type_code"]
	recuadro = ""
	if tipo in E_TICKET:
		recuadro = '<div class="recuadro g"><p>CONSUMO FINAL</p></div>'
	elif tipo in ENTRE_CONTRIBUYENTES:
		recuadro = f'<div class="recuadro g"><p>RUC COMPRADOR</p><p>{_e(r.get("doc"))}</p></div>'
	filas = [("Nombre", _e(r.get("name")))]
	if r.get("doc") and tipo not in ENTRE_CONTRIBUYENTES:
		pais = f' ({_e(r["doc_country"])})' if r.get("doc_country") else ""
		filas.append((DOCUMENTOS.get(r.get("doc_type"), "Documento"), _e(r["doc"]) + pais))
	filas.append(("Domicilio", _lugar(r.get("street"), r.get("city"), r.get("state"), r.get("country"))))
	datos = "".join(f"<p><span>{k}</span> {v}</p>" for k, v in filas if v)
	cambio = f'<p><span>Tipo de cambio</span> {_e(d["fx_rate"]).replace(".", ",")}</p>' if d.get("fx_rate") else ""
	ancho = LETRAS_RECEPTOR if recuadro else LETRAS_CONCEPTO
	crece = max(0, sum(-(-len(f"{k}: {v}") // ancho) for k, v in filas if v) - 3) * RENGLON_RECEPTOR
	return (f'<div class="receptor">{recuadro}<div class="datos">{datos}</div>'
	        f'<div class="fecha"><p><span>Fecha</span> {dia(d["issue_date"])}</p>'
	        f'<p><span>Moneda</span> {MONEDAS.get(d["currency"], _e(d["currency"]))}</p>{cambio}</div></div>'), crece


def _referencia(d: dict) -> str:
	ref = d.get("reference")
	if not ref:
		return ""
	tipo = TIPOS.get(ref["type_code"]) or TIPOS.get(ref["type_code"] - 100, "")  # 2xx: la de contingencia
	return (f'<p class="referencia"><span>Corrige</span> {tipo} {_e(ref["serie"])}-{_e(ref["number"])} del '
	        f'{dia(ref["date"])}. <span>Motivo</span> {_e(ref["reason"])}</p>')


def _totales(d: dict) -> list[tuple[str, str]]:
	t = d["totals"]
	filas = []
	for rotulo, clave in (
		("No gravado", "exempt"), ("Exportación y asimiladas", "export"),
		(f'Neto gravado al {cantidad(t["rate_minimum"])} %', "net_minimum"), (f'I.V.A. {cantidad(t["rate_minimum"])} %', "iva_minimum"),
		(f'Neto gravado al {cantidad(t["rate_basic"])} %', "net_basic"), (f'I.V.A. {cantidad(t["rate_basic"])} %', "iva_basic"),
	):
		if dec(t[clave]):
			filas.append((rotulo, numero(t[clave])))
	redondeo = dec(t["total"]) != dec(t["payable"])
	if redondeo:
		filas.append(("Total", numero(t["total"])))
		filas.append(("Redondeo", numero(dec(t["payable"]) - dec(t["total"]))))  # A-C129, con su concepto por título
	filas.append(("Total a pagar" if not d.get("reference") else "Total con redondeo" if redondeo else "Total", f'{_e(d["currency"])} {numero(t["payable"])}'))
	return filas


def _bloques(d: dict) -> list[tuple[str, float, str]]:
	"""Lo que fluye de una hoja a otra: (clase, alto en mm, HTML). Las filas, los totales (uno solo) y los renglones de la adenda."""
	out = []
	for ln in d["lines"]:
		renglones = -(-len(ln["name"]) // LETRAS_CONCEPTO) or 1
		out.append(("fila", FILA + RENGLON * (renglones - 1),
		            f'<tr><td class="n">{cantidad(ln["quantity"])}</td><td>{_e(ln["name"])}</td>'
		            f'<td class="n">{numero(ln["unit_price"])}</td><td class="n">{numero(ln["amount"])}</td></tr>'))
	totales = _totales(d)
	filas = "".join(f'<tr><th scope="row">{k}</th><td class="n">{v}</td></tr>' for k, v in totales)
	out.append(("totales", MARGEN_TOTALES + TOTAL * len(totales) + 2, f'<table class="totales">{filas}</table>'))
	for renglon in (d.get("addendum") or "").splitlines():
		if renglon.strip():
			out.append(("adenda", ADENDA * (-(-len(renglon) // LETRAS_ADENDA)), f"<p>{_e(renglon)}</p>"))
	return out


def _paginas(bloques: list[tuple[str, float, str]], alto: float) -> list[list[tuple[str, float, str]]]:
	"""Los bloques repartidos en hojas. Los totales nunca van solos: si no caben, bajan con la última línea."""
	hojas, hoja, usado = [], [], 0.0
	for bloque in bloques:
		clase, mide, _ = bloque
		primero = not any(b[0] == clase for b in hoja)
		mide += {"fila": CABECERA_TABLA, "adenda": MARGEN_ADENDA}.get(clase, 0) if primero else 0
		if hoja and usado + mide > alto:
			baja = [hoja.pop()] if clase == "totales" and hoja[-1][0] == "fila" and len(hoja) > 1 else []
			hojas.append(hoja)
			hoja = baja
			usado = sum(b[1] for b in baja) + (CABECERA_TABLA if baja else 0)
			mide = bloque[1] + {"fila": CABECERA_TABLA, "adenda": MARGEN_ADENDA}.get(clase, 0)
		hoja.append(bloque)
		usado += mide
	return [*hojas, hoja]


def _cuerpo(hoja: list[tuple[str, float, str]]) -> str:
	filas = "".join(b[2] for b in hoja if b[0] == "fila")
	adenda = "".join(b[2] for b in hoja if b[0] == "adenda")
	return ((f'<table class="detalle"><thead><tr><th class="n">Cantidad</th><th>Detalle</th><th class="n">Precio unitario</th>'
	         f'<th class="n">Importe</th></tr></thead><tbody>{filas}</tbody></table>' if filas else "")
	        + "".join(b[2] for b in hoja if b[0] == "totales")
	        + (f'<div class="adenda g"><p>ADENDA</p>{adenda}</div>' if adenda else ""))


def _pie(d: dict, qr: str, ultima: bool, pagina: str) -> str:
	cae = d["cae"]
	donde = DGI
	if d["type_code"] in E_TICKET and d.get("verify_url"):
		donde = _e(d["verify_url"]).split("://", 1)[-1].rstrip("/")
	# la DGI: «Fecha emisor», y «Res.» solo quien entró por resolución (hasta noviembre de 2018)
	alta = f'Fecha emisor {dia(d["emitter_since"])}' if d.get("emitter_since") else f'Res. {_e(d["resolution"])}'
	leyendas = (f'<p>{alta}</p><p>Puede verificar comprobante en {donde}</p><p>I.V.A. al día</p>'
	            f'<p>CAE N.º {_e(cae["id"])}</p><p>Serie {_e(d["serie"])}, del {_e(cae["from"])} al {_e(cae["to"])}</p>') if ultima else ""
	vence = (f'<div class="recuadro g"><p>CAE</p><p>Fecha de vencimiento</p><p>{dia(cae["expires_on"])}</p></div>') if ultima else ""
	return (f'<footer class="pie"><div class="sello"><div class="qr">{qr}</div>'
	        f'<p>Código de seguridad: {_e(d["security_code"])}</p></div>'
	        f'<div class="leyendas">{leyendas}</div><div class="vence">{vence}{pagina}</div></footer>')


def hojas(d: dict, logo: str = "", domicilio: str = "", qr=qr_svg) -> str:
	"""El comprobante en una o más hojas. `d`: lo que da `getCfePrint`; `domicilio`: el de la propiedad, si Gsoft aún no
	dio el del comprobante; `logo`: su `<img>`. Todo lo demás va escapado."""
	sello = qr(d["qr_url"])
	receptor, crece = _receptor(d)
	referencia = _referencia(d)
	if referencia:
		crece += 3 + RENGLON_RECEPTOR * -(-len(referencia) // 100)  # con sus etiquetas: de sobra
	paginas = _paginas(_bloques(d), CUERPO - crece)
	out = []
	for i, hoja in enumerate(paginas, 1):
		pagina = f'<p class="pagina">Página {i} de {len(paginas)}</p>' if len(paginas) > 1 else ""
		out.append(f'<section class="hoja"><header>{_emisor(d, logo, domicilio)}{_comprobante(d)}</header>{receptor}{referencia}'
		           f'<div class="cuerpo">{_cuerpo(hoja)}</div>{_pie(d, sello, i == len(paginas), pagina)}</section>')
	return "".join(out)
