"""/recibo: el recibo del hotel de un cobro de la reserva (HR-349), para el huésped y para imprimir.

Lo enlaza el correo de confirmación (kamra_uy.receipts.issue.url): `/recibo/<recibo>/<clave>` (88G: sin signos, que
Expedia los estropea; la regla está en hooks.py, website_route_rules). La dirección de antes, `/recibo?n=<recibo>&k=<clave>`,
vale siempre: ya la tienen huéspedes. Sin la clave del recibo, la página no dice nada de él (ni si existe). En el idioma con que se reservó. Sin JavaScript ni recursos externos.

Los textos están aprobados (D-HR-48, 22-11) y viven en kamra_uy/receipts/texts.py. HR-415: con la marca aplicada, la
página lleva el marco de los correos (el logo arriba y el pie, en el idioma de la página: kamra_uy/branding/pagina.py).
HR-415b: el número de la reserva y los de recibo van enteros (a 390 px «RES-2026-00085» se partía en el guion).
"""

from __future__ import annotations

import re
from html import escape

no_cache = 1
sitemap = 0


def enteros(body: str, row: dict) -> str:
    """`body` con el número de la reserva y los de recibo (el propio y, en una devolución, el devuelto) en un
    <span class="entero">, que la hoja no deja partir: el navegador corta en un guion, y un número partido no se lee."""
    ids = {escape(str(row.get(campo))) for campo in ("reservation", "receipt_no", "refund_of_no") if row.get(campo)}
    if not ids:
        return body
    patron = r"(?<![\w-])(?:" + "|".join(re.escape(i) for i in sorted(ids, key=len, reverse=True)) + r")(?![\w-])"
    return re.sub(patron, lambda m: f'<span class="entero">{m.group(0)}</span>', body)


def de_la_direccion(params) -> tuple[str | None, str | None]:
    """(recibo, clave) de la dirección, la nueva (`dato`, lo que sigue a /recibo/) o la de antes (`n` y `k`)."""
    if dato := params.get("dato"):
        recibo, _, clave = str(dato).partition("/")
        return recibo, clave
    return params.get("n"), params.get("k")


def get_context(context):
    import frappe

    from kamra_uy.branding import pagina
    from kamra_uy.receipts import issue, model
    from kamra_uy.receipts.texts import TEXTOS

    row = issue.by_key(*de_la_direccion(frappe.form_dict or {}))
    context.no_cache = 1
    if not row:
        accept = frappe.request.headers.get("Accept-Language") if getattr(frappe, "request", None) else None
        lang = model.idioma((accept or "").split(",")[0])
        context.update({"lang": lang, "found": False, "title": TEXTOS[lang]["recibo"],
                        "message": TEXTOS[lang]["no_encontrado"], "marco": pagina.marco(lang)})
        return context
    v = model.view(row)
    context.update({"lang": v["lang"], "found": True, "title": f"{v['titulo']} {row.receipt_no} · {v['emisor']}",
                    "body": enteros(model.html(v), row), "marco": pagina.marco(v["lang"])})
    return context
