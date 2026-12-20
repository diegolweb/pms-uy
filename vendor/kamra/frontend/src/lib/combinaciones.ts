/*  Hotel Roosevelt (HR-560): COPIA LITERAL de las reglas puras de varias
    habitaciones de la web del hotel, web/src/booking/reglas.ts (HR-524), en
    el commit 18df70affc85c2249f721ac0e3c126bb0460c0c3: las mismas combinaciones,
    el mismo reparto y el mismo orden que ofrece la web. No se importan de
    ahí porque el panel se construye en la imagen solo con vendor/kamra
    (el .dockerignore de la raíz): web/ no llega. Que no se separen lo
    comprueba scripts/hotel-booking-rooms.test.mjs (cada trozo, igual que en
    la web). Lo de abajo no se toca aquí: se cambia en la web y se copia. */

/** Cuántas habitaciones de cada tipo de Kamra (su `room_type`) lleva la reserva. */
export type Cantidades = Record<string, number>;
/** Lo que search_rooms da de un tipo, para estas reglas: cuántas quedan libres, cuántos caben en una y el precio de una
 *  habitación por número de personas (`by_guests[n].amount`, con impuestos y sin cupón). */
export interface Oferta { id: string; libres: number; cabe: number; precio: Record<string, number>; sena?: Record<string, number> }
/** D3: las combinaciones que se ven antes de «Ver más». */
export const COMBOS_A_LA_VISTA = 6;

export const cuantasDe = (q: Cantidades): number => Object.values(q).reduce((a, n) => a + (n > 0 ? n : 0), 0);
export const plazasDe = (q: Cantidades, ofertas: Oferta[]): number => ofertas.reduce((a, o) => a + (q[o.id] > 0 ? q[o.id] : 0) * o.cabe, 0);
/** Las ofertas de la más grande a la más chica (a igual cabida, en el orden de Kamra). */
const deMayorAMenor = (ofertas: Oferta[]): Oferta[] => [...ofertas].sort((a, b) => b.cabe - a.cabe);
/** Se puede vender: quedan y Kamra le puso precio. */
export const vendible = (o: Oferta): boolean => o.libres > 0 && Object.keys(o.precio).length > 0;

/** D4: quién va en cada habitación (por tipo, una cifra por habitación, de mayor a menor). Se llenan las grandes, ninguna
 *  queda vacía y nadie queda solo si otra lleva 3 o más. Con menos plazas que personas, se reparten las que hay. */
export function repartoDe(q: Cantidades, ofertas: Oferta[], personas: number): Record<string, number[]> {
  const fichas = deMayorAMenor(ofertas).flatMap((o) => Array<Oferta>(q[o.id] > 0 ? q[o.id] : 0).fill(o));
  let resto = Math.min(personas, plazasDe(q, ofertas)), faltan = fichas.length;
  const fila = fichas.map((o) => {
    faltan--;
    const n = Math.max(0, Math.min(o.cabe, resto - faltan));
    resto -= n;
    return { id: o.id, n };
  });
  for (const x of fila) {
    if (x.n !== 1) continue;
    const g = fila.reduce((a, b) => (b.n > a.n ? b : a));
    if (g.n > 2) { g.n--; x.n++; }
  }
  const r: Record<string, number[]> = {};
  for (const x of fila) (r[x.id] ??= []).push(x.n);
  for (const id of Object.keys(r)) r[id].sort((a, b) => b - a);
  return r;
}

/** Lo que cuesta una selección con su reparto (cada habitación al precio de las personas que lleva), en centavos enteros;
 *  null si falta el precio de alguna ocupación. Lo que se ve: el servidor vuelve a cotizar y manda al reservar (D2). */
export function totalDe(q: Cantidades, ofertas: Oferta[], personas: number): number | null {
  const r = repartoDe(q, ofertas, personas);
  let centimos = 0;
  for (const [id, gente] of Object.entries(r)) {
    const o = ofertas.find((x) => x.id === id)!;
    for (const g of gente) {
      const p = o.precio[String(g)];
      if (p === undefined || !Number.isFinite(p)) return null;
      centimos += Math.round(p * 100);
    }
  }
  return centimos / 100;
}

/** D1: el grupo cabe entero en una habitación de algún tipo libre. */
export const cabeEnUna = (ofertas: Oferta[], personas: number): boolean => ofertas.some((o) => vendible(o) && o.cabe >= personas);

export interface Combinacion { q: Cantidades; n: number; total: number; barata: boolean }
/** D3: las combinaciones de lo libre en que caben todos, sin ninguna habitación de sobra y con al menos una persona en
 *  cada una; primero las de menos habitaciones y, entre ellas, la más barata. La más barata de todas va marcada (si hay
 *  más de una) y, si quedara tras las 6 a la vista, ocupa la sexta. */
export function combinacionesDe(ofertas: Oferta[], personas: number): Combinacion[] {
  const tipos = deMayorAMenor(ofertas.filter(vendible));
  const r: Combinacion[] = [];
  const va = (i: number, q: Cantidades) => {
    if (i === tipos.length) {
      const p = plazasDe(q, tipos), n = cuantasDe(q);
      if (!n || p < personas || n > personas || tipos.some((o) => q[o.id] > 0 && p - o.cabe >= personas)) return;
      const total = totalDe(q, tipos, personas);
      if (total !== null) r.push({ q, n, total, barata: false });
      return;
    }
    const o = tipos[i];
    for (let k = 0; k <= o.libres && k * o.cabe < personas + o.cabe; k++) va(i + 1, k ? { ...q, [o.id]: k } : q);
  };
  va(0, {});
  r.sort((a, b) => a.n - b.n || a.total - b.total);
  if (r.length < 2) return r;
  const menos = r.reduce((a, b) => (b.total < a.total ? b : a));
  menos.barata = true;
  const i = r.indexOf(menos);
  if (i >= COMBOS_A_LA_VISTA) { r.splice(i, 1); r.splice(COMBOS_A_LA_VISTA - 1, 0, menos); }
  return r;
}

/** Las habitaciones que pide `book_rooms`: una entrada por habitación con sus personas (D4), de la más grande a la más chica. */
export function habitacionesParaReservar(q: Cantidades, ofertas: Oferta[], personas: number): { room_type: string; guests: number }[] {
  const r = repartoDe(q, ofertas, personas);
  return deMayorAMenor(ofertas).flatMap((o) => (r[o.id] ?? []).map((guests) => ({ room_type: o.id, guests })));
}
