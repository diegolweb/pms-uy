"""HR-393 (D-HR-48: solo el fundador autoriza textos): la semilla de «Lo que sabe la IA» no inventa nada. Cada respuesta
no vacía de kamra_uy/conserje/semilla/conocimiento-es.json está LITERAL en su fuente (la línea citada o el párrafo que
empieza en ella), quitadas solo las marcas de markdown y unidas las líneas; las preguntas que la web no contesta
(`pregunta:<clave>`) van vacías, para que las conteste el fundador en la pantalla; y ninguna lleva precios."""

import json
import re
from pathlib import Path

RAIZ = Path(__file__).resolve().parents[4]
SEMILLA = RAIZ / "apps/kamra_uy/kamra_uy/conserje/semilla/conocimiento-es.json"
FUENTES = ("web/content/es/", "apps/kamra_uy/kamra_uy/notifications/texts.py")

# 84E (el fundador, 28-12): la única que no es literal de la web. La página de condiciones habla a quien va a reservar en
# la web; la IA también contesta a quien reservó por una plataforma, que lo paga en el check-in. Texto aprobado, literal.
APROBADAS_APARTE = {
	"web/content/es/condiciones.md:70": (
		"Los huéspedes con documento uruguayo abonan un 10% de IVA adicional por las noches entre el 16 de noviembre y "
		"Semana de Turismo. En nuestra web se paga al reservar; si la reserva es de Booking, Expedia u otra plataforma, "
		"se paga al hacer el check-in."),
}


def _plano(texto: str) -> str:
	"""Sin marcas de markdown (**, enlaces [x](y) → x) y con los espacios normalizados."""
	texto = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", texto).replace("**", "")
	return " ".join(texto.split())


def _parrafo(ruta: str, linea: int) -> list[str]:
	"""Las líneas desde la citada hasta la siguiente en blanco, sin la viñeta ni el rótulo de maqueta («texto:»,
	«etiqueta:», «respuesta:»…), en plano."""
	lineas = (RAIZ / ruta).read_text(encoding="utf-8").splitlines()[linea - 1:]
	out = []
	for bruta in lineas:
		if not bruta.strip():
			break
		limpia = re.sub(r"^\s*-\s+", "", bruta)
		limpia = re.sub(r"^[a-z0-9áéíóú ]+:\s+", "", limpia, count=1)
		out.append(_plano(limpia))
	return out


def _entradas() -> list[dict]:
	return json.loads(SEMILLA.read_text(encoding="utf-8"))


def test_cada_respuesta_esta_literal_en_su_fuente() -> None:
	con_respuesta = [e for e in _entradas() if e["answer"]]
	assert len(con_respuesta) >= 30
	for e in con_respuesta:
		ruta, _, linea = e["reference"].rpartition(":")
		assert ruta.startswith(FUENTES), e["reference"]
		if e["reference"] in APROBADAS_APARTE:
			assert e["answer"] == APROBADAS_APARTE[e["reference"]]
			continue
		parrafo = _parrafo(ruta, int(linea))
		texto = "\n".join(parrafo)
		# cada línea de la respuesta, literal y en el orden de la fuente
		desde = 0
		for trozo in e["answer"].split("\n"):
			trozo = _plano(trozo)
			assert trozo, e["reference"]
			en = texto.find(trozo, desde)
			assert en >= 0, f"{e['reference']}: «{trozo[:60]}» no está literal"
			desde = en + len(trozo)


def test_las_preguntas_sin_respuesta_van_vacias_y_las_referencias_son_unicas() -> None:
	entradas = _entradas()
	preguntas = [e for e in entradas if e["reference"].startswith("pregunta:")]
	assert len(preguntas) == 11  # la de la factura la contesta la frase aprobada de texts.py:49
	assert all(e["answer"] == "" and e["question"].strip() for e in preguntas)
	assert all(e["answer"] for e in entradas if not e["reference"].startswith("pregunta:"))
	assert len({e["reference"] for e in entradas}) == len(entradas)
	assert all(0 < len(e["question"]) <= 300 and len(e["answer"]) <= 4000 for e in entradas)


def test_ninguna_respuesta_lleva_precios() -> None:
	for e in _entradas():
		assert not re.search(r"\$|\bUSD\b|U\$S", e["answer"]), e["reference"]
