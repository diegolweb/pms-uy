// Hotel Roosevelt (HR-474): the booking link to the hotel's website that
// Booking Engine → Links builds (src/lib/hotelBookingLink.ts). The website
// reads it back with its own code (web/src/booking/reglas.ts); it may not
// import Kamra's (the AGPL boundary, scripts/gates/license-boundary.sh), so
// both sides test the same cases, web/tests/unit/enlace-reserva.casos.json:
// here, that each `entrada` builds its `enlace`; there, what the website
// reads from it. Plus the voucher warnings the screen shows. No browser:
//
//   node --test scripts/hotel-booking-link.test.mjs

import assert from "node:assert/strict"
import fs from "node:fs"
import path from "node:path"
import { describe, test } from "node:test"
import { transform } from "esbuild"

const LIB = path.resolve(import.meta.dirname, "../src/lib/hotelBookingLink.ts")
const CASES = path.resolve(import.meta.dirname, "../../../../web/tests/unit/enlace-reserva.casos.json")

const { code } = await transform(fs.readFileSync(LIB, "utf8"), { loader: "ts", format: "esm" })
const { avisosCupon, enlaceReserva, mensajeReserva } =
  await import(`data:text/javascript;base64,${Buffer.from(code).toString("base64")}`)
const cases = JSON.parse(fs.readFileSync(CASES, "utf8"))

const VOUCHER = { code: "VERANO10", discount_type: "Percent", value: 10, valid_from: null, valid_to: null,
  min_nights: 1, max_uses: 0, times_used: 0 }

describe("HR-474: booking link to the hotel's website", () => {
  for (const c of cases.enlaces) {
    test(c.nombre, () => assert.equal(enlaceReserva(c.entrada), c.enlace))
  }

  test("a voucher with no limit on uses warns; one whose minimum nights the dates miss, too", () => {
    assert.deepEqual(avisosCupon({ ...VOUCHER, max_uses: 0 }), ["sin-limite"])
    assert.deepEqual(avisosCupon({ ...VOUCHER, max_uses: 1 }), [])
    assert.deepEqual(avisosCupon({ ...VOUCHER, max_uses: 1, min_nights: 3 }, 2), ["noches"])
    assert.deepEqual(avisosCupon({ ...VOUCHER, max_uses: 1, min_nights: 3 }, 3), [])
    assert.deepEqual(avisosCupon({ ...VOUCHER, max_uses: 0, min_nights: 3 }, 2), ["sin-limite", "noches"])
  })

  test("the message carries the link, in the website's language", () => {
    const link = "https://hotelrooseveltpunta.com/reservar?cupon=VERANO10&src=a$&b"
    assert.equal(mensajeReserva("es", link), `Hola, te paso el enlace para reservar en el Hotel Roosevelt:\n\n${link}`)
    assert.equal(mensajeReserva("pt", link), `Olá, segue o link para reservar no Hotel Roosevelt:\n\n${link}`)
    assert.equal(mensajeReserva("en", link), `Hello, here is the link to book at Hotel Roosevelt:\n\n${link}`)
  })

  test("82B: the message of a link that runs out says until when, and the link still goes alone in the last line", () => {
    const link = "https://hotelrooseveltpunta.com/reservar?precio=a$&b"
    const until = { date: "29-12", time: "15:26" }
    assert.equal(mensajeReserva("es", link, until),
      `Hola, te paso el enlace para reservar en el Hotel Roosevelt. Vale hasta el 29-12 a las 15:26 (hora de Uruguay):\n\n${link}`)
    assert.equal(mensajeReserva("pt", link, until),
      `Olá, segue o link para reservar no Hotel Roosevelt. Vale até 29-12 às 15:26 (horário do Uruguai):\n\n${link}`)
    assert.equal(mensajeReserva("en", link, until),
      `Hello, here is the link to book at Hotel Roosevelt. It is valid until 29-12 at 15:26 (Uruguay time):\n\n${link}`)
    assert.equal(mensajeReserva("es", link, null), `Hola, te paso el enlace para reservar en el Hotel Roosevelt:\n\n${link}`)
  })
})
