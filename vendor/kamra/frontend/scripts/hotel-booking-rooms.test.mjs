// Hotel Roosevelt (HR-560): «Booking link» offers the website's combinations of
// several rooms with a word-for-word copy of the website's rules
// (src/lib/combinaciones.ts ← web/src/booking/reglas.ts): the image builds
// the panel from vendor/kamra alone, so it cannot import them. Here, that
// every piece of the copy is still in the website's file exactly as copied,
// and that the 7 people of the request get the combinations the website gives.
//
//   node --test scripts/hotel-booking-rooms.test.mjs

import assert from "node:assert/strict"
import fs from "node:fs"
import path from "node:path"
import { describe, test } from "node:test"
import { transform } from "esbuild"

const COPY = path.resolve(import.meta.dirname, "../src/lib/combinaciones.ts")
const WEB = path.resolve(import.meta.dirname, "../../../../web/src/booking/reglas.ts")

const copy = fs.readFileSync(COPY, "utf8")
const web = fs.readFileSync(WEB, "utf8")
// the copy after its header comment, in the blank-line-separated pieces it was taken in
const pieces = copy.slice(copy.indexOf("*/") + 2).trim().split(/\n\n(?=\/\*\*|\/\/ |export )/)

describe("HR-560: the panel's copy of the website's rules for several rooms", () => {
  test("every piece is in web/src/booking/reglas.ts as it is", () => {
    assert.ok(pieces.length >= 3)
    for (const piece of pieces) assert.ok(web.includes(piece), `no longer the website's:\n${piece.slice(0, 200)}`)
  })

  test("7 people: the combinations, the cheapest marked, with the website's split", async () => {
    const { code } = await transform(copy, { loader: "ts", format: "esm" })
    const r = await import(`data:text/javascript;base64,${Buffer.from(code).toString("base64")}`)
    const ofertas = [
      { id: "DBL", libres: 3, cabe: 2, precio: { 1: 300, 2: 330 } },
      { id: "TRP", libres: 2, cabe: 3, precio: { 1: 300, 2: 330, 3: 400 } },
      { id: "APT", libres: 1, cabe: 5, precio: { 1: 400, 2: 480, 3: 520, 4: 560, 5: 600 } },
    ]
    assert.equal(r.cabeEnUna(ofertas, 7), false)
    const combos = r.combinacionesDe(ofertas, 7)
    assert.deepEqual(combos.slice(0, 2).map((c) => c.q), [{ APT: 1, DBL: 1 }, { APT: 1, TRP: 1 }])
    assert.deepEqual(combos.filter((c) => c.barata).map((c) => c.q), [{ APT: 1, DBL: 1 }])
    assert.deepEqual(r.habitacionesParaReservar({ APT: 1, DBL: 1 }, ofertas, 7),
      [{ room_type: "APT", guests: 5 }, { room_type: "DBL", guests: 2 }])
  })
})
