// A booking the platform's virtual card pays: the booking's own "Record payment"
// asks that card for its part alone, marked as charged to it, and then the guest
// for theirs (the tax of their document, an extra). Asked together and marked as
// the card's, nobody asks the guest for it again. The real ReservationDetail runs
// in headless Chromium against a stubbed server; the check-in, which shows the same
// panel, is in checkin-invoice-currency.test.mjs and the bill, in folio-charge-types.test.mjs.
//
//   node --test scripts/deposit-virtual-card.test.mjs
//
// Needs this frontend's node_modules and playwright's Chromium. No network.

import assert from "node:assert/strict"
import path from "node:path"
import { after, before, beforeEach, describe, test } from "node:test"
import { build } from "esbuild"
import { viteGlob } from "./esbuild-vite-glob.mjs"
import { chromium } from "playwright"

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

let bundle
let browser

before(async () => {
  const out = await build({
    stdin: { contents: ENTRY, resolveDir: SRC, loader: "tsx", sourcefile: "entry.tsx" },
    bundle: true,
    write: false,
    format: "esm",
    jsx: "automatic",
    outdir: "out",
    logLevel: "silent",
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

after(async () => {
  await browser?.close()
})

const LOCALE = {
  currency_symbol: "US$", locale: "es-UY", currency: "USD", tax_label: "IVA", tax_id_label: "RUT",
  tax_rates: [0, 10, 22], id_types: [], id_type_hints: {}, payment_modes: ["Cash", "Local card", "Foreign card"],
  card_payment_modes: ["Card", "Local card", "Foreign card"], virtual_card_payment_mode: "Foreign card",
  instant_payment_modes: [], outlet_payment_modes: ["Cash"], default_nationality: "", adult_age: 18,
  minor_ids: "foreign", fnb_tax_rate: 22, fnb_charge_words: [], desk_pages: [],
  integrations: { payment_gateways: ["Razorpay"], tax_return: false, verify_tax_id: false, verify_guest_id: false },
}

// what the server says of a booking with `due` left, `card` of it chargeable to the virtual card now and
// `guest` the guest's; `collector`: who is still asked
const booking = (due, card, guest, collector = "Virtual card") => ({
  name: RES, status: "Confirmed", guest: { name: "G-1", full_name: "Test Guest", phone: null },
  check_in_date: "2026-12-17", check_out_date: "2026-12-20", nights: 3, adults: 2, children: 0,
  channel: "Booking.com", special_requests: "", residence: null,
  source: "OTA", property: "Hotel T", room: null, room_type_name: "Double", open_requests: [], occupants: [], night_rates: [],
  checkin_backfill: [], booker: null, cancellation: null, group: null, warnings: {}, actions: {}, security_deposit: null,
  money: { total: 330, paid: 330 - due, due, source: "booking", has_folio: true },
  collection: { collector, channel: "Booking.com", charge_from: "2026-12-17", free_cancel_until: null,
                state: "to_collect", due, refund: 0 },
  deposit: { pct: 100, expected: 330, paid: 330 - due, due, link_url: null, link_amount: null, can_take: true,
             ...(card === null ? {} : { card_due: card, guest_due: guest }) },
})

class Server {
  constructor(detail) {
    this.detail = detail
    this.unknown = []
    this.taken = {} // key: amount, and what is taken twice with it is not
    this.cuts = 0
  }

  async answer(route) {
    const url = new URL(route.request().url())
    if (url.pathname === "/") {
      return route.fulfill({
        contentType: "text/html",
        body: `<!doctype html><html><body><div id="root"></div><script type="module" src="/app.js"></script></body></html>`,
      })
    }
    if (url.pathname === "/app.js") return route.fulfill({ contentType: "text/javascript", body: bundle })
    if (url.pathname.startsWith("/socket.io")) return route.abort()
    const method = url.pathname.replace("/api/method/", "")
    const reply = (message) => route.fulfill({ contentType: "application/json", body: JSON.stringify({ message }) })
    switch (method) {
      case "kamra.api.whoami":
        return reply({ user: "desk@example.com", full_name: "Desk", roles: ["Front Desk"] })
      case "kamra.api.property_locale":
        return reply(LOCALE)
      case "kamra.api.reservation_detail":
        return reply(this.detail)
      case "kamra.api.get_folio":
        return reply({ payments: Object.entries(this.taken).map(([idempotency_key, amount]) => ({ idempotency_key, amount })) })
      case "kamra.api.record_advance": {
        const { idempotency_key: key, amount } = route.request().postDataJSON()
        const replay = key in this.taken
        this.taken[key] ??= amount
        if (this.cuts-- > 0) return route.abort() // it arrived; what is lost is the answer
        this.detail = this.next
        return reply({ deposit: this.next.deposit, ...(replay ? { idempotent_replay: 1 } : {}) })
      }
      case "kamra.api.booking_summary_recipient":
      case "kamra.api.payment_link_recipient":
      case "kamra.payment_receipt.payment_receipt_recipient":
        return reply({ email: null })
      case "kamra_uy.caja.api.movement_for_reservation":
        return reply({ movement: null })
      case "kamra.api.payment_links":
        return reply([])
      case "kamra.ledger.list_exchange_rates":
        return reply({ business_date: "2026-12-17", rates: [{ currency: "UYU", buy_rate: 0.025, rate_date: "2026-12-17", in_use: true }] })
      default:
        this.unknown.push(method)
        return reply(null)
    }
  }
}

let pages = []
beforeEach(async () => {
  await Promise.all(pages.map((p) => p.context().close()))
  pages = []
})

async function opened(detail) {
  const server = new Server(detail)
  const context = await browser.newContext()
  await context.addInitScript(() => {
    localStorage.setItem("kamra-lang", "en")
    localStorage.setItem("kamra_property", "Hotel T")
  })
  const page = await context.newPage()
  pages.push(page)
  page.setDefaultTimeout(5000)
  page.errors = []
  page.on("pageerror", (e) => page.errors.push(String(e)))
  await page.route(`${ORIGIN}/**`, (route) => server.answer(route))
  await page.goto(`${ORIGIN}/`)
  page.server = server
  await page.getByRole("button", { name: "Record payment", exact: true }).waitFor()
    .catch((e) => { throw new Error(page.errors.join("\n") || String(e)) })
  await page.waitForTimeout(200)  // the hotel's ways to pay arrive after the first render
  return page
}

const box = (page) => page.getByLabel("Charged to Booking.com's virtual card")
const amount = (page) => page.getByLabel("Amount", { exact: true })

// what the form opens with: { amount, mode, card: the box is there and ticked }
async function asks(page) {
  await page.getByRole("button", { name: "Record payment", exact: true }).click()
  return {
    amount: await amount(page).inputValue(),
    mode: await page.getByRole("radio", { checked: true }).innerText(),
    card: (await box(page).count()) > 0 && (await box(page).isChecked()),
  }
}

async function records(page, next) {
  page.server.next = next
  const sent = page.waitForRequest((r) => r.url().endsWith("/kamra.api.record_advance"))
  await page.getByRole("button", { name: /^Record US/ }).click()
  const body = (await sent).postDataJSON()
  await amount(page).waitFor({ state: "detached" })
  await page.waitForTimeout(200)  // the booking is read again
  return { amount: body.amount, mode: body.mode, card: body.idempotency_key.startsWith("virtual-card:") }
}

describe("What a booking the platform's virtual card pays asks for", () => {
  test("the card, for its part alone; then the guest, for theirs", async () => {
    const page = await opened(booking(330, 300, 30))
    assert.deepEqual(await asks(page), { amount: "300", mode: "Foreign card", card: true })
    assert.deepEqual(await records(page, booking(30, 0, 30, "Hotel")), { amount: 300, mode: "Foreign card", card: true })
    assert.deepEqual(await asks(page), { amount: "30", mode: "Cash", card: false })
    assert.deepEqual(await records(page, booking(0, 0, 0, "Hotel")), { amount: 30, mode: "Cash", card: false })
    assert.deepEqual(page.errors, [])
  })

  test("after a cut, what arrived is said before another amount is taken, and pressed again it is; the same one already there is said, and pressed once more it is another", async () => {
    const page = await opened(booking(330, null, null, "Hotel"))
    await page.setViewportSize({ width: 390, height: 500 })
    page.server.next = booking(100, null, null, "Hotel")
    const said = page.getByText(/This payment was already recorded before the connection dropped/)
    const take = async (what, cuts = 0) => {
      page.server.cuts = cuts
      if (!(await amount(page).count())) await asks(page)
      await amount(page).fill(String(what))
      await page.getByRole("button", { name: /^Record US/ }).click()
      if (cuts) await page.getByText(/Can't reach Kamra right now/).waitFor()
      else await page.waitForTimeout(300)
      return [Object.values(page.server.taken), await said.count()]
    }
    await take(100, 2)
    assert.deepEqual(await take(60), [[100], 0])
    assert.equal(await page.getByText(/The earlier payment, from before the connection dropped, was recorded/).count(), 1)
    assert.equal(await amount(page).inputValue(), "60", "what was written stays")
    assert.deepEqual(await take(60), [[100, 60], 0])
    await take(70, 2)
    assert.deepEqual(await take(70), [[100, 60, 70], 1])
    await page.waitForTimeout(700) // it goes there smoothly
    const { y, height } = await said.boundingBox()
    assert.ok(y >= 0 && y + height <= 500, `in sight: ${y} to ${y + height}`)
    assert.equal(await amount(page).count(), 0, "its form is closed, as when it goes well")
    assert.deepEqual(await take(70), [[100, 60, 70, 70], 0])
  })

  test("before the card can be charged, the guest for theirs, by any way to pay; nothing when it is all the card's", async () => {
    const page = await opened(booking(330, 0, 30))
    assert.deepEqual(await asks(page), { amount: "30", mode: "Cash", card: false })
    await page.getByRole("radio", { name: "Foreign card" }).click()
    assert.equal(await box(page).isChecked(), false)
    const cards = await opened(booking(300, 0, 0))
    assert.deepEqual(await asks(cards), { amount: "", mode: "Cash", card: false })
  })

  test("a link, and money of another currency, are the guest's", async () => {
    const page = await opened(booking(330, 300, 30))
    await page.getByRole("button", { name: "Send payment link" }).click()
    assert.equal(await amount(page).inputValue(), "30")
    await page.getByRole("button", { name: "Cancel" }).click()
    assert.equal((await asks(page)).amount, "300")
    await page.getByRole("radio", { name: "Cash" }).click()
    await page.getByLabel("Currency the guest pays in").selectOption("UYU")
    assert.equal(await amount(page).inputValue(), "1200.00")
    await page.getByRole("radio", { name: "Foreign card" }).click()
    assert.equal(await amount(page).inputValue(), "300")
  })

  test("any other booking, as it was: all that is due, with the first way to pay", async () => {
    const page = await opened(booking(330, null, null, "Hotel"))
    assert.deepEqual(await asks(page), { amount: "330", mode: "Cash", card: false })
  })

  test("its card says what the guest pays, and apart what is charged to the card, which is what its form asks (89A)", async () => {
    const detail = booking(1168, 1168, 0)
    detail.deposit.guest_pays = { total: 1460, paid: 1460, left: 0, covered: 0, covered_by: null, advance: 0, ended: false,
      platform: { channel: "Despegar", amount: 1460 }, card: { channel: "Despegar", amount: 1168, declined: false } }
    const page = await opened(detail)
    const said = await page.locator("h3", { hasText: /^Deposit$/ }).locator("xpath=../..").innerText()
    assert.match(said, /Paid\s+Stay total\s+US\$1\.460,00\s+Paid\s+US\$1\.460,00\s+Still due\s+US\$0,00\s/)
    assert.match(said, /The guest paid US\$1\.460,00 to Despegar\./)
    assert.match(said, /To charge to Despegar's card: US\$1\.168,00/)
    assert.deepEqual(await asks(page), { amount: "1168", mode: "Foreign card", card: true })
  })

  test("what a company takes on credit is not said as paid, nor what the platform collected offered here (89A)", async () => {
    const credit = booking(0, null, null, "Hotel")
    credit.deposit = { ...credit.deposit, expected: 0, paid: 0, guest_pays: { total: 330, paid: 0, left: 0, covered: 330,
      covered_by: { company: "Acme" }, advance: 0, ended: false, platform: null, card: null } }
    const card = (page) => page.locator("h3", { hasText: /^Deposit$/ }).locator("xpath=../..").innerText()
    assert.match(await card(await opened(credit)), /^Deposit\s+Not paid\s[^]*On credit to Acme: US\$330,00/)
    const page = await opened(credit)
    // gone, its guest paid their extras: the company still owes the rest
    const gone = { ...credit, status: "Checked Out", deposit: { ...credit.deposit, paid: 30, can_take: false,
      guest_pays: { ...credit.deposit.guest_pays, total: 360, paid: 30 } } }
    page.server.detail = gone
    await page.reload()
    await page.getByText("On credit to Acme: US$330,00").waitFor()
    assert.match(await card(page), /^Deposit\s+Part paid\s/)
    page.server.detail = { ...credit, collection: { ...credit.collection, collector: "OTA", state: "ota_paid", channel: "Airbnb" },
      deposit: { ...credit.deposit, due: 30, guest_pays: { total: 330, paid: 300, left: 30, covered: 0, covered_by: null, advance: 0,
        ended: false, platform: { channel: "Airbnb", amount: 300 }, card: null } } }
    await page.reload()
    await page.getByText("The guest paid US$300,00 to Airbnb. What is still due is paid at the hotel.").waitFor()
    assert.equal(await page.getByRole("button", { name: "Record payment", exact: true }).count(), 0)
  })
})
