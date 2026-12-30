// "Change guests" on a confirmed booking's page (kamra.party_change): the desk reads the total before and after, what is
// paid and what is left before saving, the save carries the total it read, a room that does not sleep them says what to
// do, and a save refused because the booking moved meanwhile shows the new figures. The real ReservationDetail in
// headless Chromium against a stubbed server:
//
//   node --test scripts/party-change.test.mjs

import assert from "node:assert/strict"
import path from "node:path"
import { after, afterEach, before, test } from "node:test"
import { build } from "esbuild"
import { chromium } from "playwright"
import { viteGlob } from "./esbuild-vite-glob.mjs"

const SRC = path.resolve(import.meta.dirname, "../src")
const ORIGIN = "http://kamra.test"
const RES = "RES-T-0001"
const ENTRY = `
import { createRoot } from "react-dom/client"
import { MemoryRouter } from "react-router-dom"
import { AuthProvider } from "./lib/auth"
import ReservationDetail from "./screens/ReservationDetail"
import { initLang } from "./lib/dir"

initLang().then(() => createRoot(document.getElementById("root")!).render(
  <MemoryRouter>
    <AuthProvider>
      <ReservationDetail row={{ name: "${RES}" }} reload={() => {}} onClose={() => {}} />
    </AuthProvider>
  </MemoryRouter>,
))
`

let bundle, browser
const open = []

before(async () => {
  const out = await build({
    stdin: { contents: ENTRY, resolveDir: SRC, loader: "tsx", sourcefile: "entry.tsx" },
    bundle: true, write: false, format: "esm", jsx: "automatic", outdir: "out", logLevel: "silent",
    define: {
      "process.env.NODE_ENV": '"development"',
      "import.meta.env": JSON.stringify({ PROD: false, DEV: true, MODE: "test", BASE_URL: "/" }),
    },
    plugins: [viteGlob],
    loader: { ".png": "dataurl", ".svg": "dataurl", ".jpg": "dataurl", ".woff2": "dataurl" },
  })
  bundle = out.outputFiles.find((f) => f.path.endsWith(".js")).text
  browser = await chromium.launch()
})
after(() => browser?.close())
afterEach(() => Promise.all(open.splice(0).map((p) => p.context().close())))

const LOCALE = {
  currency_symbol: "US$", locale: "es-UY", currency: "USD", tax_label: "IVA", tax_id_label: "RUT", tax_rates: [0, 10, 22],
  id_types: [], id_type_hints: {}, payment_modes: ["Cash"], card_payment_modes: [], instant_payment_modes: [],
  outlet_payment_modes: ["Cash"], default_nationality: "", adult_age: 18, minor_ids: "foreign", fnb_tax_rate: 22,
  fnb_charge_words: [], desk_pages: [], integrations: { payment_gateways: [], tax_return: false, verify_tax_id: false, verify_guest_id: false },
}
const booking = (status, adults, children) => ({
  name: RES, status, guest: { name: "G-1", full_name: "Test Guest", phone: null },
  check_in_date: "2026-12-29", check_out_date: "2027-01-03", nights: 5, adults, children, channel: null, special_requests: "",
  residence: null, source: "Website", property: "Hotel T", room: "HT-121", room_number: "121", room_type_name: "Triple",
  open_requests: [], occupants: [], night_rates: [], checkin_backfill: [], booker: null, cancellation: null, group: null,
  warnings: {}, actions: {}, security_deposit: null, money: { total: 1075, paid: 500, due: 575, source: "booking", has_folio: true },
  collection: null, deposit: { pct: 100, expected: 1075, paid: 500, due: 575, link_url: null, link_amount: null, can_take: true },
})
const NO_ROOM = "En la habitación 121 (Triple) caben 3. Para añadir personas, primero cambie la habitación."
const MOVED = "El nuevo total es US$ 1.300,00, no los US$ 1.250,00 que se le mostraron."

/** The page of a booking for two, by the front desk, in Spanish. `prices`: the total for three, each time it is asked. */
async function page({ status = "Confirmed", prices = [1250], more = {}, kept = 1075, roles = ["Front Desk"], party = [2, 0], extra = null, credit = 0,
                        folio = "FOL-T" } = {}) {
  const sent = []
  const context = await browser.newContext({ viewport: { width: 390, height: 844 } })
  await context.addInitScript(() => {
    localStorage.setItem("kamra-lang", "es")
    localStorage.setItem("kamra_property", "Hotel T")
  })
  const p = await context.newPage()
  open.push(p)
  p.setDefaultTimeout(5000)
  await p.route(`${ORIGIN}/**`, (route) => {
    const url = new URL(route.request().url())
    if (url.pathname === "/")
      return route.fulfill({ contentType: "text/html", body: `<!doctype html><html><body><div id="root"></div><script type="module" src="/app.js"></script></body></html>` })
    if (url.pathname === "/app.js") return route.fulfill({ contentType: "text/javascript", body: bundle })
    if (url.pathname.startsWith("/socket.io")) return route.abort()
    const method = url.pathname.replace("/api/method/", "")
    const reply = (message) => route.fulfill({ contentType: "application/json", body: JSON.stringify({ message }) })
    const refuse = (message) => route.fulfill({ status: 417, contentType: "application/json", body: JSON.stringify({
      exc_type: "ValidationError", _server_messages: JSON.stringify([JSON.stringify({ message })]) }) })
    const asked = route.request().method() === "POST" ? route.request().postDataJSON() : Object.fromEntries(url.searchParams)
    switch (method) {
      case "kamra.api.whoami": return reply({ user: "desk@example.com", full_name: "Desk", roles })
      case "kamra.api.property_locale": return reply(LOCALE)
      case "kamra.api.reservation_detail": return reply({ ...booking(status, ...party), folio_name: folio })
      case "kamra.api.open_booking_folio": {
        sent.push(asked)
        return reply("FOL-NEW")
      }
      case "kamra.api.payment_links": return reply([])
      case "kamra_uy.caja.api.movement_for_reservation": return reply({ movement: null })
      case "kamra.api.booking_summary_recipient":
      case "kamra.api.payment_link_recipient":
      case "kamra.payment_receipt.payment_receipt_recipient": return reply({ email: null })
      case "kamra.party_change.party_preview": {
        const [adults, children] = [Number(asked.adults), Number(asked.children)]
        if (adults + children > 3) return refuse(NO_ROOM)
        const changes = adults !== party[0] || children !== party[1]
        const total = changes ? prices[0] : kept
        return reply({ changes, current_amount: 1075, new_amount: total, paid: 500, new_balance: total - 500, kept_balance: 575, invoiced: null,
                       kept: null, channel: null, ...(changes ? more : {}),
                       extra: extra && { ...extra, suggested: Array.isArray(extra.suggested) ? extra.suggested[adults] : extra.suggested } })
      }
      case "kamra.party_change.change_party": {
        sent.push(asked)
        if (prices.length > 1) {
          prices.shift()
          return refuse(MOVED)
        }
        party = [Number(asked.adults), Number(asked.children)]
        return reply({ ok: true, link_notice: null, credit })
      }
      default: return reply(null)
    }
  })
  await p.goto(`${ORIGIN}/`)
  await p.getByText(`${party[0]} adultos`).first().waitFor()
  return { p, sent }
}
const box = async (p) => {
  await p.getByRole("button", { name: "Cambiar personas", exact: true }).click()
  return p.getByRole("dialog", { name: "Cambiar personas" })
}
const text = async (where) => (await where.innerText()).replace(/\s+/g, " ")
const more = (dialog, n = 0) => dialog.getByRole("button", { name: "más", exact: true }).nth(n).click()

test("one more: the total before and after, what is paid and what is left; saved with the total that was read", async () => {
  const { p, sent } = await page()
  const dialog = await box(p)
  await dialog.getByText(/Total:/).waitFor()
  assert.equal(await dialog.getByRole("button", { name: "Guardar" }).isDisabled(), true) // nothing to save yet
  assert.equal(await dialog.getByRole("checkbox").count(), 0) // nor another price
  assert.match(await text(dialog), /Test Guest · 121 Triple · 5 noches/)
  await more(dialog)
  await dialog.getByText(/Cambiar el total/).waitFor()
  assert.equal(await dialog.getByRole("checkbox").isChecked(), true)
  assert.match(await text(dialog), /Cambiar el total de US\$ ?1\.075(,00)? a US\$ ?1\.250(,00)? Pagado hasta ahora: US\$ ?500(,00)?\. Pendiente de pago tras este cambio: US\$ ?750(,00)?\./)
  await dialog.getByRole("button", { name: "Guardar" }).click()
  await dialog.waitFor({ state: "detached" })
  await p.getByText("3 adultos").first().waitFor()
  assert.deepEqual(sent, [{ reservation: RES, adults: 3, children: 0, expected_total: 1250, keep_price: 0 }])
})

test("the box unticked keeps the total: what is left to pay follows it, and the save says so", async () => {
  const { p, sent } = await page()
  const dialog = await box(p)
  await more(dialog)
  await dialog.getByRole("checkbox").uncheck()
  assert.match(await text(dialog), /El total se queda en US\$ ?1\.075(,00)?\. Pagado hasta ahora: US\$ ?500(,00)?\. Pendiente de pago tras este cambio: US\$ ?575(,00)?\./)
  await dialog.getByRole("button", { name: "Guardar" }).click()
  await dialog.waitFor({ state: "detached" })
  assert.deepEqual(sent, [{ reservation: RES, adults: 3, children: 0, expected_total: 1075, keep_price: 1 }])
})

test("a price kept before can still be charged: the box is there, empty, and nothing is saved until it is ticked", async () => {
  const { p, sent } = await page({ kept: 1250 })
  const dialog = await box(p)
  await dialog.getByText(/El total se queda en/).waitFor()
  const save = dialog.getByRole("button", { name: "Guardar" })
  assert.equal(await save.isDisabled(), true)
  await dialog.getByRole("checkbox").check()
  await save.click()
  await dialog.waitFor({ state: "detached" })
  assert.deepEqual(sent, [{ reservation: RES, adults: 2, children: 0, expected_total: 1250, keep_price: 0 }])
})

test("what the desk marked for another party is not carried back to the booking's own: the box is empty again and nothing is saved", async () => {
  const { p, sent } = await page({ kept: 1250, prices: [1300] })
  const dialog = await box(p)
  await dialog.getByText(/El total se queda en/).waitFor()
  await more(dialog)
  await dialog.getByText(/a US\$ ?1\.300/).waitFor()
  await dialog.getByRole("checkbox").uncheck()
  await dialog.getByRole("checkbox").check()
  await dialog.getByRole("button", { name: "menos", exact: true }).first().click()
  await dialog.getByText(/a US\$ ?1\.250/).waitFor()
  assert.equal(await dialog.getByRole("checkbox").isChecked(), false)
  assert.equal(await dialog.getByRole("button", { name: "Guardar" }).isDisabled(), true)
  assert.deepEqual(sent, [])
})

test("fewer people for a higher total: the box starts empty, whatever was marked for more of them; ticked by hand, it charges", async () => {
  const { p, sent } = await page({ party: [2, 1], prices: [1250] })
  const dialog = await box(p)
  const fewer = () => dialog.getByRole("button", { name: "menos", exact: true })
  await dialog.getByText(/Total:/).waitFor()
  await fewer().nth(1).click()
  await dialog.getByText(/El total se queda en US\$ ?1\.075/).waitFor()
  assert.equal(await dialog.getByRole("checkbox").isChecked(), false)
  // as many as before, in another way: as always, ticked
  await more(dialog)
  await dialog.getByText(/El total se queda en/).waitFor({ state: "detached" })
  await dialog.getByRole("checkbox").uncheck()
  await dialog.getByRole("checkbox").check()
  await fewer().first().click()
  await dialog.getByText(/El total se queda en/).waitFor()
  assert.equal(await dialog.getByRole("checkbox").isChecked(), false)
  await dialog.getByRole("checkbox").check()
  await dialog.getByRole("button", { name: "Guardar" }).click()
  await dialog.waitFor({ state: "detached" })
  assert.deepEqual(sent, [{ reservation: RES, adults: 2, children: 0, expected_total: 1250, keep_price: 0 }])
})

test("a room that does not sleep them says what to do, and nothing can be saved", async () => {
  const { p, sent } = await page()
  const dialog = await box(p)
  await more(dialog)
  await more(dialog, 1)
  assert.equal(await text(dialog.getByRole("alert")), NO_ROOM)
  assert.equal(await dialog.getByRole("button", { name: "Guardar" }).isDisabled(), true)
  assert.deepEqual(sent, [])
})

test("the booking moved meanwhile: it says so and shows the new total before it can be saved", async () => {
  const { p, sent } = await page({ prices: [1250, 1300] })
  const dialog = await box(p)
  await more(dialog)
  await dialog.getByText(/1\.250/).waitFor()
  await dialog.getByRole("button", { name: "Guardar" }).click()
  await dialog.getByText(/a US\$ ?1\.300/).waitFor()
  assert.equal(await text(dialog.getByRole("alert")), MOVED)
  await dialog.getByRole("button", { name: "Guardar" }).click()
  await dialog.waitFor({ state: "detached" })
  assert.deepEqual(sent.map((s) => s.expected_total), [1250, 1300])
})

test("a platform's booking keeps its total and the box says who set it or who collects it", async () => {
  for (const [kept, channel, says] of [
    ["platform", "Booking.com", "El total no cambia solo: el precio lo puso Booking.com. Si acordó cobrar más, use «Cambiar el precio total»."],
    ["collected", "Airbnb", "El total no cambia: lo cobra Airbnb. La diferencia se acuerda allí o se cobra aparte en el hotel."],
  ]) {
    const { p } = await page({ prices: [1075], more: { kept, channel } })
    const dialog = await box(p)
    await more(dialog)
    await dialog.getByText(says).waitFor()
    assert.equal(await dialog.getByRole("checkbox").count(), 0)
    assert.match(await text(dialog), /Total: US\$ ?1\.075/)
  }
})

const AIRBNB = {
  how: "charge", suggested: [0, 0, 0, 200], amount: 0, charged: 0, with_tax: 200, tax_rate: 0, now_price: 1250, sold_price: 1050,
  sold_type: "Doble", sold_guests: 2, balance: 0, platform_amount: 1050, card: false, stuck: null,
}
const saves = (dialog) => dialog.getByRole("button", { name: "Guardar" })

test("a platform collects it: the difference is proposed for one more, in its box, and saved as it was left", async () => {
  const { p, sent } = await page({ prices: [1075], more: { kept: "collected", channel: "Airbnb" }, extra: AIRBNB })
  const dialog = await box(p)
  await dialog.getByText(/Total:/).waitFor()
  assert.equal(await dialog.getByRole("checkbox").count(), 0) // two were sold: nothing to charge
  await more(dialog)
  const amount = dialog.getByRole("textbox", { name: "Diferencia a cobrar" })
  assert.equal(await amount.inputValue(), "200,00")
  assert.match(await text(dialog), /Airbnb cobra US\$ ?1\.050(,00)?: no cambia\. Cobrar la diferencia en el hotel ?US\$ Triple para 3: US\$ ?1\.250(,00)?\. ?Lo vendido, Doble para 2: US\$ ?1\.050(,00)?\..* Pendiente de pago tras este cambio: US\$ ?200(,00)?\./)
  await amount.fill("")
  assert.equal(await saves(dialog).isDisabled(), true)
  await amount.fill("150,5")
  assert.match(await text(dialog), /Pendiente de pago tras este cambio: US\$ ?150,50\./)
  await saves(dialog).click()
  await dialog.waitFor({ state: "detached" })
  assert.deepEqual(sent, [{ reservation: RES, adults: 3, children: 0, expected_total: 1075, keep_price: 0, extra_amount: 150.5, expected_extra: 0 }])
})

test("the same people: the charge can be put on, with its tax, or taken off, and what the guest had paid is said before closing", async () => {
  const on = await page({ party: [3, 0], more: {}, extra: { ...AIRBNB, tax_rate: 10 } })
  let dialog = await box(on.p)
  await dialog.getByRole("checkbox").waitFor()
  assert.deepEqual([await dialog.getByRole("checkbox").isChecked(), await saves(dialog).isDisabled()], [false, true])
  await dialog.getByRole("checkbox").check()
  assert.match(await text(dialog), /Con el IVA, US\$ ?220(,00)?\./)
  await saves(dialog).click()
  await dialog.waitFor({ state: "detached" })
  assert.deepEqual(on.sent.map((s) => [s.extra_amount, s.expected_extra]), [[200, 0]])

  const off = await page({ party: [3, 0], credit: 200, extra: { ...AIRBNB, amount: 200, charged: 200, balance: -200 } })
  dialog = await box(off.p)
  await dialog.getByText("Desmárquela para quitar el cargo.").waitFor()
  assert.equal(await saves(dialog).isDisabled(), true)
  await dialog.getByRole("checkbox").uncheck()
  await saves(dialog).click()
  await dialog.getByText(/devuélvale US\$ ?200(,00)? antes del check-in/).waitFor()
  await dialog.getByRole("button", { name: "Cerrar" }).click()
  await dialog.waitFor({ state: "detached" })
  assert.deepEqual(off.sent.map((s) => [s.extra_amount, s.expected_extra]), [[0, 200]])
})

test("back to the two that were sold: the charge starts unticked; one it cannot change is said and left alone", async () => {
  const { p, sent } = await page({ party: [3, 0], prices: [1075], more: { kept: "collected", channel: "Airbnb" },
    extra: { ...AIRBNB, amount: 200, charged: 200 } })
  let dialog = await box(p)
  await dialog.getByRole("checkbox").waitFor()
  await dialog.getByRole("button", { name: "menos", exact: true }).first().click()
  await dialog.getByText("Desmárquela", { exact: false }).waitFor({ state: "detached" })
  assert.equal(await dialog.getByRole("checkbox").isChecked(), false)
  await saves(dialog).click()
  await dialog.waitFor({ state: "detached" })
  assert.deepEqual(sent.map((s) => [s.adults, s.extra_amount, s.expected_extra]), [[2, 0, 200]])

  const stuck = await page({ prices: [1075], extra: { ...AIRBNB, amount: 200, charged: 200, stuck: "UT closed" } })
  dialog = await box(stuck.p)
  await more(dialog)
  await dialog.getByText("UT closed").waitFor()
  assert.equal(await dialog.getByRole("checkbox").count(), 0)
  await saves(dialog).click()
  await dialog.waitFor({ state: "detached" })
  assert.deepEqual(stuck.sent.map((s) => "extra_amount" in s), [false])
})

test("the hotel collects it: the difference goes in the total, and the box says from what to what", async () => {
  const { p, sent } = await page({ prices: [1075], more: { kept: "platform", channel: "Booking.com" },
    extra: { ...AIRBNB, how: "total", balance: 1075 } })
  const dialog = await box(p)
  await more(dialog)
  await dialog.getByText(/El total pasa de US\$ ?1\.075(,00)? a US\$ ?1\.275(,00)?\./).waitFor()
  assert.match(await text(dialog), /Pendiente de pago tras este cambio: US\$ ?1\.275(,00)?\./)
  await saves(dialog).click()
  await dialog.waitFor({ state: "detached" })
  assert.deepEqual(sent.map((s) => [s.expected_total, s.extra_amount]), [[1075, 200]])
})

test("before check-in the folio is opened from the page, by who may bill, when there is none", async () => {
  const opens = (p) => p.getByRole("button", { name: "Abrir folio", exact: true })
  const { p, sent } = await page({ folio: null })
  await opens(p).click()
  await p.waitForTimeout(100)
  assert.deepEqual(sent, [{ reservation: RES }])
  for (const over of [{}, { folio: null, status: "Pending Payment" }, { folio: null, roles: ["Revenue Manager"] }])
    assert.equal(await opens((await page(over)).p).count(), 0)
})

test("only on a confirmed booking, and only for who may price it", async () => {
  for (const over of [{ status: "Checked In" }, { status: "Pending Payment" }, { roles: ["Housekeeping"] }]) {
    const { p } = await page(over)
    assert.equal(await p.getByRole("button", { name: "Cambiar personas", exact: true }).count(), 0)
  }
})
