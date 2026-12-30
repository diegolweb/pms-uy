"""/pagar/<idioma>#<token>, /cambio/<idioma>#<token> y /reservar/<idioma>#llegada/<día>/…/fin: el paso a la web de un enlace
que sale por Expedia (88G, 91A).

Los enlaces de pago y los de un cambio son de la web y llevan `#t=<token>`; Expedia estropea el `=` y no se abren
(kamra_uy.pure.expedia). Por Expedia salen con esta dirección, sin signos, y esta página lleva a la de siempre.

El token va en el fragmento: el navegador no lo manda a ningún servidor, tampoco a este. Lo lee la propia página, que mira
que tenga la forma de uno de los tres y salta a SU página de la web, la de la configuración del sitio
(kamra_uy.notifications.expedia.destinos): nada de la dirección decide adónde. Sin un token con su forma, o sin JavaScript,
queda una frase con el teléfono del hotel.

Un «Enlace de reserva» lleva en la web sus datos en la consulta (`?llegada=…&cupon=…`); aquí van en el fragmento, nombre y
valor entre barras, y la página los vuelve a poner en la consulta de la reserva de la web: solo los que la web lee, cada uno
con su forma (kamra_uy.pure.expedia.RESERVA), y solo si llegaron enteros, con el `fin` del final.
"""

from __future__ import annotations

no_cache = 1
sitemap = 0

TEXTS = {
    "es": {
        "title": "Hotel Roosevelt",
        "message": "No se pudo abrir el enlace. Hay que copiarlo entero, como está en el mensaje, y abrirlo otra vez.",
        "phone": "Si sigue sin abrirse, el teléfono del hotel es",
    },
    "pt": {
        "title": "Hotel Roosevelt",
        "message": "Não foi possível abrir o link. Copie o link inteiro, como está na mensagem, e abra de novo.",
        "phone": "Se ainda assim não abrir, o telefone do hotel é",
    },
    "en": {
        "title": "Hotel Roosevelt",
        "message": "This link could not be opened. Copy the whole link from the message and open it again.",
        "phone": "If it still does not open, call the hotel at",
    },
}


def get_context(context):
    import frappe

    from kamra_uy.branding import marca, pagina
    from kamra_uy.notifications import expedia
    from kamra_uy.pure.expedia import FIN, RESERVA

    lang = marca.idioma((frappe.form_dict or {}).get("idioma"))
    # el hotel de la web pública, como kamra.public_api.default_property, pero sin error si no hay ninguno
    prop = next(iter(frappe.get_all("Property", fields=["property_name", "phone"], limit=1,
                                    order_by="booking_engine_enabled desc")), {})
    phone = (prop.get("phone") or "").strip()
    context.no_cache = 1
    context.update({"lang": lang, "title": prop.get("property_name") or TEXTS[lang]["title"], "text": TEXTS[lang],
                    "phone": phone, "tel": "".join(c for c in phone if c.isdigit() or c == "+"),
                    "targets": expedia.destinos(lang), "formas": {"fin": FIN, "datos": RESERVA},
                    "marco": pagina.marco(lang)})
    return context
