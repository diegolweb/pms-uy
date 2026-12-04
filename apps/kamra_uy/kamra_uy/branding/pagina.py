"""El marco del correo en las páginas del huésped a las que se llega desde un correo (HR-415): /recibo y /pago.

El fundador (03-12): que esas páginas se vean como los correos, con el logo arriba y el mismo pie. Aquí no se copia el
HTML del correo: las piezas son las de correo.py (el logo de la cabecera, enlazado a la web en ese idioma, y el pie
morado con el logo blanco, el contacto, la dirección, la privacidad, las condiciones si están aprobadas y los derechos),
y los colores, la letra y el radio, los de la marca guardada. Lo que cambia es la maqueta, que en una página es de la
web: se lee a 360, 390 y 1280 px sin scroll lateral, y al imprimir (el recibo) sale sin fondos ni pie, con el logo.

    marco = pagina.marco(idioma)   # None sin marca aplicada (aplica.py): la página sale como antes
    # la plantilla: <body class="con-marca"> · <style>{{ marco.estilo }}</style>
    #               <div class="marco"><header class="marco-cabecera">{{ marco.cabecera }}</header> <main>…</main>
    #               <footer class="marco-pie">{{ marco.pie }}</footer></div>

Los valores que entran en la hoja (colores, radio, pila de letra, pesos) los valida marca.validar al aplicar la marca.
"""

from __future__ import annotations

from kamra_uy.branding import correo
from kamra_uy.branding import marca as marca_

# El ancho de la tarjeta, el del correo; por debajo de esto más el margen, la tarjeta ocupa el ancho con 16 px a cada lado.
ANCHO = correo.ANCHO_TARJETA

# HR-415b: el pie no partía «Condiciones de reserva y cancelación» teniendo sitio. Dos causas:
# - el <p> de la página (16 px en /recibo, 18,4 en /pago) pisaba la letra del pie: sus <p> solo traen margen y color, y la
#   letra (14/20) la heredan de su celda, como en el correo;
# - los dos enlaces legales van en la misma línea («Política de privacidad · Condiciones…») y el corte caía DENTRO del
#   segundo. En bloque (inline-block), un enlace baja entero a la línea siguiente cuando cabe en ella, y solo se parte por
#   dentro si no cabe en ninguna: sin `nowrap`, así que a 360 px no hay desplazamiento lateral.
PIE = """  .con-marca .marco-pie p { font-size: inherit; line-height: inherit; }
  .con-marca .marco-pie p a { display: inline-block; }"""


def _estilo(m: dict) -> str:
	c, f = m["color"], m["fuente"]
	return f"""
  body.con-marca {{ display: block; min-height: 0; background: {c["lavanda"]}; color: {c["tinta"]};
                   font-family: {f["pila"]}; font-weight: {f["texto"]}; }}
  .con-marca .marco {{ max-width: {ANCHO}px; margin: 32px auto; background: {c["blanco"]};
                      border-radius: {m["radio"]["llavero"]}; overflow: hidden; }}
  .con-marca .marco-cabecera {{ padding: 32px 32px 8px 32px; }}
  .con-marca .marco-cabecera a {{ display: inline-block; }}
  .con-marca main {{ max-width: none; margin: 0; padding: 24px 32px 32px 32px; background: none; border-radius: 0;
                    box-shadow: none; border-top: 0; }}
  .con-marca h1 {{ font-weight: {f["enfasis"]}; }}
  .con-marca th {{ color: {c["tinta-suave"]}; }}
  .con-marca .marco-pie table {{ width: 100%; border-collapse: collapse; }}
{PIE}
  @media (max-width: {ANCHO + 32}px) {{
    .con-marca .marco {{ margin: 16px; }}
  }}
  @media (max-width: 480px) {{
    .con-marca .marco-cabecera {{ padding: 24px 20px 8px 20px; }}
    .con-marca main {{ padding: 16px 20px 24px 20px; }}
    .con-marca .marco-pie [data-marca="pie"] {{ padding: 24px 20px !important; }}
  }}
  @media print {{
    body.con-marca {{ background: none; }}
    .con-marca .marco {{ margin: 0; max-width: none; border-radius: 0; border-top: 0; }}
    .con-marca .marco-cabecera {{ padding: 0 0 16px 0; }}
    .con-marca main {{ padding: 0; }}
    .con-marca .marco-pie {{ display: none; }}
  }}
"""


def marco(idioma: str | None = None) -> dict | None:
	"""El logo de arriba, el pie y la hoja del marco en `idioma` (es, pt o en; otro o ninguno → es). None sin marca."""
	m = marca_.guardada()
	if not m:
		return None
	datos = m["idiomas"][marca_.idioma(idioma)]
	tabla = 'role="presentation" cellpadding="0" cellspacing="0" border="0" width="100%"'
	return {
		"cabecera": correo._logo(m, datos),
		"pie": f"<table {tabla}><tr>{correo._pie(m, datos, marca_.idioma(idioma))}</tr></table>",
		"estilo": _estilo(m),
	}
