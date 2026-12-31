// The folio's hand-posted charge types follow the property's desk panel
// (kamra.localization.desk_panel, on kamra.api.property_locale as
// `desk_panel.charge_types`): Uruguay's hotel only charges the room, so the
// list keeps Misc, Early Check-in, Late Checkout and Stolen / Damaged Items,
// and a charge posted without touching the list goes as Misc - never as Food
// & Beverage (with its tax) as Kamra presets it. Without the list, Kamra's ten.
// The real FolioView runs in headless Chromium against a stubbed server:
//
//   node --test scripts/folio-charge-types.test.mjs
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
const FOLIO = "FOLIO-T-0002"

const ENTRY = `
import { createRoot } from "react-dom/client"
import { MemoryRouter, Route, Routes } from "react-router-dom"
import { AuthProvider } from "./lib/auth"
import FolioView from "./screens/FolioView"
import { StayBilling } from "./components/RoomStayPanels"
import CRS from "./screens/CRS"
import { initLang } from "./lib/dir"

initLang().then(() => createRoot(document.getElementById("root")!).render(
  <MemoryRouter initialEntries={["/billing/${FOLIO}" + location.search]}>
    <AuthProvider>
      <Routes>
        <Route path="/billing/:name" element={location.search === "?room"
          ? <StayBilling d={{ stay: { name: "RES-T-1" } } as any} onChanged={() => {}} />
          : location.search === "?trip" ? <CRS /> : <FolioView />} />
      </Routes>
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
  bundle = {
    js: out.outputFiles.find((f) => f.path.endsWith(".js")).text,
    css: out.outputFiles.find((f) => f.path.endsWith(".css"))?.text ?? "",
  }
  browser = await chromium.launch()
})

after(async () => {
  await browser?.close()
})

const PANEL_TYPES = ["Misc", "Early Check-in", "Late Checkout", "Stolen / Damaged Items"]
const KAMRA_TYPES = [
  "Food & Beverage", "Minibar", "Laundry", "Spa", "Taxi",
  "Early Check-in", "Late Checkout", "Pet Charge", "Stolen / Damaged Items", "Misc",
]

const BILL = {
  folio: {
    name: FOLIO, property: "Hotel T", status: "Open", folio_type: "Guest", invoice_number: null,
    guest_name: "Test Guest", charges: [], payments: [],
    charges_total: 0, tax_total: 0, grand_total: 0, payments_total: 0, balance: 0,
  },
  property: {
    name: "Hotel T", legal_name: null, logo_url: null, address: "1 Test St", state: null, gstin: null,
    phone: null, email: null, sac: null, place_of_supply: null, tax_id_label: "Tax ID", tax_note: "",
  },
  stay: { reservation: null, company: null },
  gst_summary: [],
  bill_to: null,
  statutory: null,
  fiscal_documents: null,
  document: {
    title: "Provisional Bill", title_local: null, is_final: false, number: FOLIO, date: "2026-12-10",
    amount_in_words: "", footer: null, service_code_label: null,
  },
  lines: [],
  guest: { name: "Test Guest", phone: null, email: "guest@example.com", nationality: null, address: "", id_type: null },
  summary_by_head: [],
  tax_summary: [],
}

const LOCALE = {
  currency_symbol: "$", locale: "es-UY", currency: "UYU", tax_label: "IVA", tax_id_label: "RUT",
  tax_rates: [0, 10, 22], id_types: [], id_type_hints: {}, payment_modes: ["Cash"],
  instant_payment_modes: [], outlet_payment_modes: ["Cash"], default_nationality: "", adult_age: 18,
  minor_ids: "foreign", fnb_tax_rate: 22, fnb_charge_words: ["food", "beverage", "restaurant"], desk_pages: [],
  integrations: { payment_gateways: [], tax_return: false, verify_tax_id: false, verify_guest_id: false },
}

const PANEL = {
  profiles: [{ id: "recepcion", roles: ["Front Desk", "Night Auditor"], only: true,
               apps: [{ app: "front-desk", groups: [{ title: "", paths: ["/", "/billing"] }] }],
               also: [], home: null }],
  charge_types: PANEL_TYPES,
}

class Server {
  constructor(locale, bill = BILL) {
    this.locale = locale
    this.bill = bill
    this.unknown = []
    this.posted = []
    this.cuts = 0
    this.gone = 0
    this.company = [] // the charges that went on the company's bill
  }

  async answer(route) {
    const url = new URL(route.request().url())
    if (url.pathname === "/") {
      return route.fulfill({
        contentType: "text/html",
        body: `<!doctype html><html><head><style>${bundle.css}</style></head>` +
          `<body><div id="root"></div><script type="module" src="/app.js"></script></body></html>`,
      })
    }
    if (url.pathname === "/app.js") return route.fulfill({ contentType: "text/javascript", body: bundle.js })
    if (url.pathname.startsWith("/socket.io")) return route.abort()
    const method = url.pathname.replace("/api/method/", "")
    const reply = (message) => route.fulfill({ contentType: "application/json", body: JSON.stringify({ message }) })
    switch (method) {
      case "kamra.api.whoami":
        return reply({ user: "desk@example.com", full_name: "Desk", roles: ["Front Desk"] })
      case "kamra.api.folio_invoice":
        return reply(this.bill)
      case "kamra.api.property_locale":
        return reply(this.locale)
      case "kamra.api.add_folio_charge":
      case "kamra.api.post_stay_charge":
      case "kamra.api.add_folio_payment":
      case "kamra.api.refund_folio_payment": {
        const asked = route.request().postDataJSON()
        this.posted.push(asked)
        if (this.cuts <= 0 && this.gone-- > 0) return route.abort() // it never arrived
        // as the server: a key it has is not done again
        const { charges, payments } = this.bill.folio
        const line = { name: `L${this.posted.length}`, posting_date: "2026-12-10", total: asked.amount, ...asked,
          ...(method.endsWith("refund_folio_payment") ? { amount: -asked.amount } : {}) }
        const on = method.endsWith("post_stay_charge") ? this.company : method.endsWith("payment") ? payments : charges
        const replay = on.some((l) => l.idempotency_key === asked.idempotency_key)
        if (!replay && on === this.company) on.push(line)
        else if (!replay)
          this.bill = { ...this.bill, folio: { ...this.bill.folio, [on === payments ? "payments" : "charges"]: [...on, line] } }
        if (this.cuts-- > 0) return route.abort() // it arrived; what is lost is the answer
        return reply({ ok: true, ...(replay ? { idempotent_replay: 1 } : {}) })
      }
      case "kamra.api.get_folio":
        return reply(this.bill.folio)
      case "kamra.api.reservation_folios":
        return reply([{ name: FOLIO, folio_type: "Guest", status: "Open", grand_total: 0, payments_total: 0, balance: this.bill.folio.balance }])
      case "kamra.ledger.list_exchange_rates":
        return reply({ business_date: "2026-12-10", rates: [] })
      case "kamra.ledger.list_reason_codes":
        return reply([])
      case "kamra.api.allowance_requests":
        return reply({ requests: [], can_decide: false })
      case "kamra.api.payment_links":
        return reply([])
      case "kamra.payments.gateway_refunds":
        return reply({ gateway: null, payments: [] })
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

// a desk that never opened Kamra in this browser: no cached locale, the list comes after the first render
async function opened(locale, bill, query = "", server = new Server(locale, bill)) {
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
  await page.goto(`${ORIGIN}/${query}`)
  await page.getByText(query === "?trip" ? "Test Traveller" : "Post a charge").first().waitFor()
  page.server = server
  return page
}

// the charge form: its type list is the select that offers Late Checkout
const form = (page) => page.locator("select:has(option[value='Late Checkout'])").locator("xpath=..")

async function typesShown(page, expected) {
  const select = form(page).locator("select").first()
  await page.waitForFunction(
    (n) => document.querySelector("select:has(option[value='Late Checkout'])")?.options.length === n,
    expected.length,
  )
  return select.locator("option").evaluateAll((opts) => opts.map((o) => o.value))
}

async function post(page) {
  // the card also holds the discount and the allowance: the charge's own fields come first
  await form(page).locator("input[type='number']").first().fill("150")
  const rate = form(page).locator("select[aria-label='IVA rate']").first()
  if (await rate.count()) await rate.selectOption("22")
  const sent = page.waitForRequest((r) => r.url().endsWith("/kamra.api.add_folio_charge"))
  await form(page).getByRole("button", { name: "Post", exact: true }).first().click()
  await sent
  return page.server.posted.at(-1)
}

describe("The folio's hand-posted charge types", () => {
  test("with the hotel's list: its four, Misc preset, and an untouched charge posts as Misc", async () => {
    const page = await opened({ ...LOCALE, desk_panel: PANEL })
    assert.deepEqual(await typesShown(page, PANEL_TYPES), PANEL_TYPES)
    assert.equal(await form(page).locator("select").first().inputValue(), "Misc")
    const body = await post(page)
    assert.equal(body.charge_type, "Misc", "never Kamra's Food & Beverage preset")
    assert.equal(body.amount, 150)
    assert.equal(body.gst_rate, 22)
    assert.deepEqual(page.errors, [])
  })

  test("with the hotel's list: a type picked from it is the one posted", async () => {
    const page = await opened({ ...LOCALE, desk_panel: PANEL })
    await typesShown(page, PANEL_TYPES)
    await form(page).locator("select").first().selectOption("Late Checkout")
    const body = await post(page)
    assert.equal(body.charge_type, "Late Checkout")
  })

  test("without a list: Kamra's ten, Food & Beverage preset", async () => {
    const page = await opened(LOCALE)
    assert.deepEqual(await typesShown(page, KAMRA_TYPES), KAMRA_TYPES)
    assert.equal(await form(page).locator("select").first().inputValue(), "Food & Beverage")
    const body = await post(page)
    assert.equal(body.charge_type, "Food & Beverage")
    assert.deepEqual(page.errors, [])
  })
})

test("a charge whose answer is lost goes again with its key, by itself and by hand; the next one has another", async () => {
  const page = await opened({ ...LOCALE, desk_panel: PANEL })
  page.server.cuts = 2
  await post(page)
  await page.getByText(/Can't reach Kamra right now/).waitFor()
  await post(page)
  await page.getByText(/Can't reach Kamra right now/).waitFor({ state: "detached" })
  await page.waitForTimeout(200)
  await post(page)
  const keys = page.server.posted.map((b) => b.idempotency_key)
  assert.equal(keys.length, 4)
  assert.ok(keys[0])
  assert.deepEqual(keys.map((k) => k === keys[0]), [true, true, true, false])
})

// a phone's screen, long enough a page for the notice at its top to be out of sight
async function onPhone(page) {
  await page.setViewportSize({ width: 390, height: 500 })
  await page.addStyleTag({ content: "#root { padding-bottom: 600px } button { scroll-margin: 40px }" })
}
async function inSight(page, said) {
  await page.waitForTimeout(700) // it goes there smoothly
  const { y, height } = await page.getByText(said).boundingBox()
  assert.ok(y > -1 && y + height < 501, `in sight: ${y} to ${y + height}`)
}

const CUT = /Can't reach Kamra right now/
const CHARGED = /This charge was already on the bill from before the connection dropped/
const PAID = /This payment was already recorded before the connection dropped/
const OTHER = /The earlier payment, from before the connection dropped, was recorded/
const REFUNDED = /This refund was already made before the connection dropped/

test("a charge that arrived with its answer lost, seen on the bill after something else, and another one the same: two", async () => {
  const page = await opened({ ...LOCALE, desk_panel: PANEL })
  Object.assign(page.server, { cuts: 1, gone: 1 })
  await post(page)
  await page.getByText(CUT).waitFor()
  const read = page.waitForResponse((r) => r.url().includes("kamra.api.folio_invoice"))
  await page.locator("input[type='number']").last().fill("10")
  await page.getByRole("button", { name: "Record", exact: true }).click()
  await read
  await page.waitForTimeout(200)
  await post(page)
  await page.waitForTimeout(200)
  assert.equal(page.server.bill.folio.charges.length, 2)
  assert.equal(await page.getByText(CHARGED).count(), 0)
})

test("asked for again after a cut, what was already done is said, not taken for another; written again it is", async () => {
  // the room's sheet, and the charge went on the company's bill, that it does not show
  const page = await opened(LOCALE, BILL, "?room")
  await onPhone(page)
  const done = () => page.server.company.length
  const box = page.getByRole("button", { name: "Post charge" }).locator("xpath=..")
  const press = () => page.getByRole("button", { name: "Post charge" }).click()
  const fill = async (what = "Taxi") => {
    await box.locator("input[inputmode='decimal']").fill("150")
    await box.getByPlaceholder("Two club sandwiches").fill(what)
  }
  // one cut, that the panel's own repeat gets over: it went well the first time
  page.server.cuts = 1
  await fill()
  await press()
  await page.getByText("Charge posted.").waitFor()
  assert.deepEqual([done(), page.server.posted.length, await page.getByText(CHARGED).count()], [1, 2, 0])
  page.server.cuts = 2
  await fill()
  await press()
  await page.getByText(CUT).waitFor()
  await fill("Parking") // another one in between, answered
  await press()
  await page.getByText("Charge posted.").waitFor()
  await fill()
  await press()
  await page.getByText(CHARGED).waitFor()
  assert.deepEqual([done(), await page.getByText("Charge posted.").count()], [3, 0])
  await inSight(page, CHARGED)
  // nothing is left written: pressed again, nothing goes
  assert.equal(await box.locator("input[inputmode='decimal']").inputValue(), "")
  assert.equal(await box.getByPlaceholder("Two club sandwiches").inputValue(), "")
  assert.equal(await page.getByRole("button", { name: "Post charge" }).isDisabled(), true)
  await fill()
  await press()
  await page.getByText("Charge posted.").waitFor()
  assert.deepEqual([done(), await page.getByText(CHARGED).count()], [4, 0])
})

test("on the bill, a charge that was already there is said in sight, and leaves nothing written to post again", async () => {
  const page = await opened({ ...LOCALE, desk_panel: PANEL })
  await onPhone(page)
  page.server.cuts = 2
  await form(page).getByPlaceholder("Description").fill("Taxi")
  await post(page)
  await page.getByText(CUT).waitFor()
  await post(page)
  await page.getByText(CHARGED).waitFor()
  await inSight(page, CHARGED)
  assert.equal(await form(page).locator("input[type='number']").first().inputValue(), "")
  assert.equal(await form(page).getByPlaceholder("Description").inputValue(), "")
  assert.equal(await form(page).getByRole("button", { name: "Post", exact: true }).first().isDisabled(), true)
  assert.equal(page.server.bill.folio.charges.length, 1)
})

test("a refund asked for again after a cut says it was already made and closes its form; asked for once more it is another", async () => {
  const page = await opened(LOCALE, { ...BILL, folio: { ...BILL.folio, balance: -300, payments_total: 300,
    payments: [{ name: "P1", posting_date: "2026-12-10", mode: "Cash", payment_kind: "Payment", amount: 300 }] } })
  await onPhone(page)
  const refunds = () => page.server.bill.folio.payments.length - 1
  const fill = async () => {
    await page.getByRole("button", { name: /^Refund money/ }).click()
    await page.getByPlaceholder("Reason (required - e.g. deposit returned)").fill("Paid twice")
  }
  await fill()
  const press = () => page.getByRole("button", { name: "Refund", exact: true }).click()
  page.server.cuts = 2
  await press()
  await page.getByText(CUT).waitFor()
  await press()
  await page.getByText(REFUNDED).waitFor()
  assert.equal(refunds(), 1)
  await inSight(page, REFUNDED)
  assert.equal(await page.getByRole("button", { name: "Refund", exact: true }).count(), 0)
  await fill()
  await press()
  await page.getByText(REFUNDED).waitFor({ state: "detached" })
  await page.waitForTimeout(200)
  assert.equal(refunds(), 2)
})

// the bill's screen and the room's sheet: how each takes a payment
const TAKES = {
  "the bill": { query: "", amount: (page) => page.locator("input[type='number']").last(), record: "Record",
    mode: (page) => page.locator("select:has(option[value='Payment Link'])").first() },
  "the room's sheet": { query: "?room", record: "Record payment",
    amount: (page) => page.getByRole("button", { name: "Record payment", exact: true }).locator("xpath=..").locator("input[inputmode='decimal']").first(),
    mode: (page) => page.getByRole("button", { name: "Record payment", exact: true }).locator("xpath=..").getByLabel("How") },
}
for (const [where, at] of Object.entries(TAKES)) {
  test(`${where}: after a cut, one that arrived is said before another amount or mode is taken, and pressed again it is; the same one seen on the bill is another`, async () => {
    // something is owed all along: what is left is proposed, but never after "already recorded"
    const page = await opened({ ...LOCALE, payment_modes: ["Cash", "Cheque"] }, { ...BILL, folio: { ...BILL.folio, balance: 500 } }, at.query)
    await onPhone(page)
    const record = page.getByRole("button", { name: at.record, exact: true })
    const paid = () => page.server.bill.folio.payments.map((p) => `${p.mode} ${p.amount}`)
    await page.waitForTimeout(200)
    const take = async (amount, mode = "Cash", cuts = 0) => {
      page.server.cuts = cuts
      await at.mode(page).selectOption(mode)
      await at.amount(page).fill(String(amount))
      await page.getByRole("button", { name: at.record, exact: true }).click()
      if (cuts > 1) await page.getByText(CUT).waitFor()
      else await page.waitForTimeout(cuts ? 1200 : 300)
      return page.getByText(PAID).count()
    }
    // what arrived is said, and nothing taken; the same press again takes it
    const told = async (amount, mode) => {
      const had = paid().length
      assert.equal(await take(amount, mode), 0)
      assert.deepEqual([await page.getByText(OTHER).count(), await page.getByText("Payment recorded.").count(), paid().length], [1, 0, had])
      await inSight(page, OTHER)
      assert.equal(await at.amount(page).inputValue(), String(amount), "what was written stays")
      await record.click()
      await page.waitForTimeout(300)
      assert.equal(paid().length, had + 1)
      assert.equal(await page.getByText(OTHER).count(), 0)
    }
    assert.equal(await take(10, "Cash", 1), 0) // one cut: it goes again by itself, once and with nothing said
    assert.deepEqual(paid(), ["Cash 10"])
    await take(100, "Cash", 2)
    await told(60)
    assert.deepEqual(paid(), ["Cash 10", "Cash 100", "Cash 60"], "another amount")
    assert.equal(await take(100), 0)
    assert.deepEqual(paid().slice(3), ["Cash 100"], "the same, seen on the bill")
    await take(70, "Cash", 2)
    await told(70, "Cheque")
    assert.deepEqual(paid().slice(4), ["Cash 70", "Cheque 70"], "another mode")
    await take(80, "Cash", 2)
    assert.equal(await take(80), 1)
    assert.equal(await page.getByText("Payment recorded.").count(), 0)
    assert.equal(paid().length, 7)
    await inSight(page, PAID)
    assert.equal(await at.amount(page).inputValue(), "")
    assert.equal(await record.isDisabled(), true)
    assert.equal(await take(80), 0)
    assert.equal(paid().length, 8)
    assert.deepEqual(page.errors, [])
  })
}

// two stays, one bill each: an advance is split over them, every share with its key
class TripServer extends Server {
  bills = { "RES-A": [], "RES-B": [] }
  taken = []

  async answer(route) {
    const method = new URL(route.request().url()).pathname.replace("/api/method/", "")
    const reply = (message) => route.fulfill({ contentType: "application/json", body: JSON.stringify({ message }) })
    const paid = (res) => this.bills[res].reduce((sum, p) => sum + p.amount, 0)
    const legs = Object.keys(this.bills).map((reservation) => ({
      reservation, property: "Hotel T", property_name: "Hotel T", city: null, room: null, room_type_name: "Twin", status: "Confirmed",
      check_in_date: "2026-12-20", check_out_date: "2026-12-21", currency: "UYU", currency_symbol: "$",
      amount_after_tax: 500, advance_paid: paid(reservation), advance_percent: 100, deposit_due: 500 - paid(reservation),
    }))
    const advance_paid = paid("RES-A") + paid("RES-B")
    const trip = { name: "TRIP-1", guest_name: "Test Traveller", status: "Confirmed", check_in_date: "2026-12-20",
      check_out_date: "2026-12-21", legs, total: 1000, advance_paid, advance_due: 1000 - advance_paid }
    const split = (amount) => {
      const first = Math.min(amount, 500 - paid("RES-A"))
      return [first, amount - first]
    }
    const asked = method.startsWith("kamra.") ? route.request().postDataJSON() ?? {} : {}
    switch (method) {
      case "kamra.crs.list_itineraries":
        return reply([trip])
      case "kamra.crs.get_itinerary":
        return reply(trip)
      case "kamra.crs.trip_advance_preview": {
        const amount = asked.amount ?? trip.advance_due
        if (amount > trip.advance_due) return route.fulfill({ status: 417, contentType: "application/json", body: "{}" })
        return reply({ amount, currency: "UYU", currency_symbol: "$", advance_due: trip.advance_due, unpaid: trip.advance_due,
          legs: legs.map((l, i) => ({ ...l, advance_due: l.deposit_due, share: split(amount)[i] })) })
      }
      case "kamra.crs.record_trip_advance": {
        const replay = Object.values(this.bills).flat().some((p) => p.idempotency_key === asked.idempotency_key)
        if (!replay) {
          this.taken.push(`${asked.mode} ${asked.amount}`)
          split(asked.amount).forEach((amount, i) => amount && this.bills[legs[i].reservation].push({ amount, idempotency_key: asked.idempotency_key }))
        }
        if (this.cuts-- > 0) return route.abort() // it arrived; what is lost is the answer
        const was = this.bills
        return reply({ ...trip, advance_paid: Object.values(was).flat().reduce((sum, p) => sum + p.amount, 0),
          ...(replay ? { idempotent_replay: 1 } : {}) })
      }
      case "kamra.api.get_folio":
        return reply(this.bills[asked.reservation].length ? { payments: this.bills[asked.reservation] } : null)
      default:
        return super.answer(route)
    }
  }
}

test("a trip's advance: after a cut, one that arrived is said before another mode or amount is taken, and pressed again it is; the same one is said and leaves nothing written", async () => {
  const locale = { ...LOCALE, payment_modes: ["Cash", "Cheque"] }
  const page = await opened(locale, undefined, "?trip", new TripServer(locale))
  await onPhone(page)
  await page.getByText("Test Traveller").first().click()
  const amount = page.getByLabel("Amount", { exact: true })
  const take = page.getByRole("button", { name: /^Take \$/ })
  const ask = async (what, mode, cuts = 0) => {
    page.server.cuts = cuts
    if (!(await amount.count())) await page.getByRole("button", { name: "Take trip advance" }).click()
    await amount.fill(String(what))
    await amount.press("Tab")
    await page.waitForTimeout(200) // its split
    await page.getByLabel("Payment mode").selectOption(mode)
    await take.click()
    if (cuts > 1) await page.getByText(CUT).waitFor()
    else await page.waitForTimeout(cuts ? 1200 : 300)
  }
  await ask(300, "Cash", 1) // one cut: it goes again by itself, with nothing said
  assert.deepEqual([page.server.taken, await page.getByText(PAID).count()], [["Cash 300"], 0])

  await ask(100, "Cash", 2)
  await ask(100, "Cheque")
  assert.deepEqual(page.server.taken, ["Cash 300", "Cash 100"], "said first, not taken twice")
  await inSight(page, OTHER)
  assert.deepEqual([await amount.inputValue(), await page.getByLabel("Payment mode").inputValue()], ["100", "Cheque"], "what was written stays")
  assert.equal(await page.getByText(/advance paid \$400/).count(), 1, "the trip shows what arrived")
  await take.click()
  await page.waitForTimeout(300)
  assert.deepEqual(page.server.taken.slice(2), ["Cheque 100"])
  assert.equal(await page.getByText(OTHER).count(), 0)

  await ask(150, "Cash", 2)
  await ask(150, "Cash")
  assert.deepEqual(page.server.taken.slice(3), ["Cash 150"])
  await inSight(page, PAID)
  assert.equal(await amount.count(), 0, "its form is closed, as when it goes well")

  // the other one is for more than the trip owes now: said too, and it cannot be taken
  await ask(200, "Cash", 2)
  await page.getByLabel("Payment mode").selectOption("Cheque")
  await take.click()
  await inSight(page, OTHER)
  assert.equal(await page.getByRole("button", { name: "Take advance", exact: true }).isDisabled(), true)
  assert.deepEqual(page.server.taken.slice(4), ["Cash 200"])
  assert.deepEqual(page.errors, [])
})

test("a trip's advance: a split that comes late changes neither the mode nor the amount on screen, the last one asked for wins, and a closed form stays closed", async () => {
  const locale = { ...LOCALE, payment_modes: ["Cash", "Cheque"] }
  const server = new TripServer(locale)
  const page = await opened(locale, undefined, "?trip", server)
  await page.getByText("Test Traveller").first().click()
  await page.getByRole("button", { name: "Take trip advance" }).click()
  const amount = page.getByLabel("Amount", { exact: true })
  const mode = page.getByLabel("Payment mode")
  const written = async () => [await amount.inputValue(), await mode.inputValue()]
  await amount.waitFor()
  assert.deepEqual(await written(), ["1000", "Cash"], "it opens with what is due and the first mode")

  // from here each split waits for its turn: answered by hand, in the order the test wants
  const waiting = []
  const answer = server.answer.bind(server)
  server.answer = (route) => route.request().url().endsWith("trip_advance_preview")
    ? void waiting.push(() => answer(route)) : answer(route)
  const ask = async (what) => {
    const n = waiting.length
    await amount.fill(String(what))
    await amount.press("Tab")
    for (let i = 0; waiting.length === n && i < 50; i++) await page.waitForTimeout(20)
    assert.equal(waiting.length, n + 1)
    return async () => { await waiting[n](); await page.waitForTimeout(150) }
  }
  const take = (what) => page.getByRole("button", { name: `Take $${what},00`, exact: true })

  let late = await ask(300)
  await mode.selectOption("Cheque")
  await late()
  assert.deepEqual(await written(), ["300", "Cheque"], "the mode picked meanwhile stays")
  assert.equal(await take(300).isEnabled(), true)

  late = await ask(200)
  await amount.fill("250")
  await late()
  assert.deepEqual(await written(), ["250", "Cheque"], "the amount being written stays")
  assert.equal(await take(200).isDisabled(), true, "and the other one's split cannot be taken")

  late = await ask(5000) // more than it owes: refused
  await mode.selectOption("Cash")
  await amount.fill("400")
  await late()
  assert.deepEqual(await written(), ["400", "Cash"], "also when the answer is an error")

  const first = await ask(100)
  const last = await ask(150)
  await last()
  await first()
  assert.deepEqual(await written(), ["150", "Cash"])
  assert.equal(await take(150).isEnabled(), true, "the last split asked for, though it answered first")

  late = await ask(120)
  await page.getByRole("button", { name: "Close", exact: true }).last().click()
  await late()
  assert.equal(await amount.count(), 0, "closed meanwhile, it stays closed")
  assert.deepEqual([server.taken, page.errors], [[], []])
})

for (const [where, at] of Object.entries(TAKES)) {
  test(`${where}: the mode picked for the next payment while one is being recorded stays`, async () => {
    const page = await opened({ ...LOCALE, payment_modes: ["Cash", "Cheque"] }, undefined, at.query)
    const answer = page.server.answer.bind(page.server)
    let arrive
    page.server.answer = (route) => route.request().url().endsWith("add_folio_payment")
      ? void (arrive = () => answer(route)) : answer(route)
    await page.waitForTimeout(200)
    await at.mode(page).selectOption("Cash")
    await at.amount(page).fill("100")
    await page.getByRole("button", { name: at.record, exact: true }).click()
    for (let i = 0; !arrive && i < 50; i++) await page.waitForTimeout(20)
    await at.mode(page).selectOption("Cheque")
    await arrive()
    await page.waitForTimeout(300)
    assert.deepEqual([page.server.posted.map((p) => p.mode), await at.mode(page).inputValue()], [["Cash"], "Cheque"])
    assert.deepEqual(page.errors, [])
  })
}

test("the room's sheet: the type and tax rate picked for the next charge while one is being posted stay, and go with it", async () => {
  const page = await opened(LOCALE, undefined, "?room")
  const answer = page.server.answer.bind(page.server)
  let arrive
  page.server.answer = (route) => route.request().url().endsWith("post_stay_charge") && !arrive
    ? void (arrive = () => answer(route)) : answer(route)
  await page.waitForTimeout(200)
  const box = page.getByRole("button", { name: "Post charge" }).locator("xpath=..")
  const type = box.locator("select:has(option[value='Late Checkout'])")
  const rate = box.getByLabel("IVA rate")
  const post = async (what) => {
    await box.locator("input[inputmode='decimal']").fill("150")
    await box.getByPlaceholder("Two club sandwiches").fill(what)
    await page.getByRole("button", { name: "Post charge" }).click()
  }
  await type.selectOption("Taxi")
  await rate.selectOption("10")
  await post("Taxi")
  for (let i = 0; !arrive && i < 50; i++) await page.waitForTimeout(20)
  await type.selectOption("Late Checkout")
  await rate.selectOption("22")
  await arrive()
  await page.getByText("Charge posted.").waitFor()
  await post("Late")
  await page.waitForTimeout(300)
  assert.deepEqual(page.server.posted.map((c) => [c.charge_type, c.gst_rate]), [["Taxi", 10], ["Late Checkout", 22]])
  assert.deepEqual(page.errors, [])
})

test("on the bill, a posted charge leaves nothing written to post twice, and its type stays; the next one written while it is being posted stays", async () => {
  const page = await opened({ ...LOCALE, desk_panel: PANEL })
  const amount = form(page).locator("input[type='number']").first()
  const what = form(page).getByPlaceholder("Description")
  const type = form(page).locator("select").first()
  const button = form(page).getByRole("button", { name: "Post", exact: true }).first()
  const written = async () => [await type.inputValue(), await amount.inputValue(), await what.inputValue()]
  await typesShown(page, PANEL_TYPES)
  await type.selectOption("Late Checkout")
  await what.fill("Until 15:00")
  await post(page)
  await page.waitForTimeout(300)
  assert.deepEqual(await written(), ["Late Checkout", "", ""])
  assert.equal(await button.isDisabled(), true, "pressed again, nothing goes")

  const answer = page.server.answer.bind(page.server)
  let arrive
  page.server.answer = (route) => route.request().url().endsWith("add_folio_charge")
    ? void (arrive = () => answer(route)) : answer(route)
  await amount.fill("80")
  await what.fill("Taxi")
  await button.click()
  for (let i = 0; !arrive && i < 50; i++) await page.waitForTimeout(20)
  await amount.fill("90")
  await what.fill("Parking")
  await arrive()
  await page.waitForTimeout(300)
  assert.deepEqual(await written(), ["Late Checkout", "90", "Parking"])
  assert.deepEqual([page.server.posted.map((c) => c.amount), page.errors], [[150, 80], []])
})

describe("The way to pay a payment opens with", () => {
  const CARDS = { ...LOCALE, payment_modes: ["Cash", "Local card", "Foreign card"], card_payment_modes: ["Card", "Local card", "Foreign card"],
    virtual_card_payment_mode: "Foreign card" }
  // `card`: what may be charged to the virtual card now; `guest`: what is left for the guest to pay without it (null on a
  // stay no such card pays, and on a bill that is not the one it is charged on)
  const owed = (balance, card, guest = card === null ? null : Math.max(0, balance - card)) => ({
    ...BILL, folio: { ...BILL.folio, balance },
    stay: { ...BILL.stay, virtual_card: card === null ? null : "Booking.com", virtual_card_due: card ?? 0, guest_due: guest },
  })
  const mode = (page) => page.locator("select:has(option[value='Payment Link'])").first()
  // the one it opens with, once the amount is there
  async function opens(bill, query, locale = CARDS) {
    const page = await opened(locale, bill, query)
    await page.waitForFunction(() => [...document.querySelectorAll("input[type='number']")].some((i) => Number(i.value) > 0))
    await page.waitForTimeout(200)
    return page
  }

  const box = (page) => page.getByLabel("Charged to Booking.com's virtual card")
  // what Record sends: the key with the card's mark in front, or not
  async function recorded(page) {
    const sent = page.waitForRequest((r) => r.url().endsWith("/kamra.api.add_folio_payment"))
    await page.getByRole("button", { name: "Record", exact: true }).click()
    const body = (await sent).postDataJSON()
    await page.waitForTimeout(200)  // the bill is read again
    return { mode: body.mode, amount: body.amount, card: body.idempotency_key.startsWith("virtual-card:") }
  }

  test("a virtual card's charge opens with a card, and the desk can change it; any other, with cash", async () => {
    const page = await opens(owed(150, 100), "?virtual_card=1")  // Today's row
    assert.equal(await mode(page).inputValue(), "Foreign card")
    await mode(page).selectOption("Cash")
    await post(page)  // the bill is read again
    await page.waitForTimeout(200)
    assert.equal(await mode(page).inputValue(), "Cash")
    assert.equal(await mode(await opens(owed(100, 100))).inputValue(), "Foreign card")  // the bill, all of it the card's
    assert.equal(await mode(await opens(owed(150, 100))).inputValue(), "Foreign card")  // part of it is the guest's: the card first
    assert.equal(await mode(await opens(owed(150, null))).inputValue(), "Cash")
    // a property that does not take the card named for it: its first card
    const other = { ...CARDS, payment_modes: ["Cash", "Local card"] }
    assert.equal(await mode(await opens(owed(100, 100), "", other)).inputValue(), "Local card")
  })

  test("it opens marked as charged to the virtual card, and goes as the card's; what the guest pays, never", async () => {
    const page = await opens(owed(100, 100))
    assert.equal(await box(page).isChecked(), true)
    page.server.bill = owed(50, 0)  // the card paid its part: what is left is the guest's
    assert.deepEqual(await recorded(page), { mode: "Foreign card", amount: 100, card: true })
    assert.equal(await box(page).count(), 0)
    assert.deepEqual(await recorded(page), { mode: "Cash", amount: 50, card: false })

    // the desk takes it off, and it stays off: just the card's part by a card is asked whose card it was
    // first (D-HR-169), and goes as the answer says
    for (const [answer, card] of [["No, it is the guest's card", false], ["Yes", true]]) {
      const unticked = await opens(owed(100, 100))
      await box(unticked).uncheck()
      await post(unticked)
      await unticked.waitForTimeout(200)
      const sent = unticked.waitForRequest((r) => r.url().endsWith("/kamra.api.add_folio_payment"))
      await unticked.getByRole("button", { name: "Record", exact: true }).click()
      await unticked.getByRole("alertdialog").getByRole("button", { name: answer, exact: true }).click()
      const body = (await sent).postDataJSON()
      assert.deepEqual([body.idempotency_key.startsWith("virtual-card:"), body.guest_card], [card, card ? undefined : 1])
    }

    // in house, 30 of tax by the guest's document and the nights still to come: the bill asks for nothing yet
    const nights = await opens(owed(0, 300, 30))
    nights.server.bill = owed(-300, 0, 30)
    assert.deepEqual(await recorded(nights), { mode: "Foreign card", amount: 300, card: true })
    assert.deepEqual(await recorded(nights), { mode: "Cash", amount: 30, card: false })

    // the guest pays theirs first: their amount, never the card's; then the card is asked again
    const theirs = await opens(owed(20, 300, 50))
    await box(theirs).uncheck()
    await post(theirs)
    await theirs.waitForTimeout(200)
    theirs.server.bill = owed(0, 300, 0)
    assert.deepEqual(await recorded(theirs), { mode: "Foreign card", amount: 50, card: false })
    assert.deepEqual(await recorded(theirs), { mode: "Foreign card", amount: 300, card: true })

    // before the card's first day, what is the guest's
    const early = await opens(owed(0, 0, 20))
    assert.equal(await mode(early).inputValue(), "Cash")
    await mode(early).selectOption("Foreign card")
    assert.deepEqual(await recorded(early), { mode: "Foreign card", amount: 20, card: false })

    // another bill of the stay: its own balance, the guest's
    const other = await opens(owed(20, 300, null))
    assert.equal(await mode(other).inputValue(), "Cash")
    assert.equal((await recorded(other)).amount, 20)
  })
})
