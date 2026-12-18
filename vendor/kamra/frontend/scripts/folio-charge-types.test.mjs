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
import { initLang } from "./lib/dir"

initLang().then(() => createRoot(document.getElementById("root")!).render(
  <MemoryRouter initialEntries={["/billing/${FOLIO}" + location.search]}>
    <AuthProvider>
      <Routes>
        <Route path="/billing/:name" element={<FolioView />} />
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
        this.posted.push(route.request().postDataJSON())
        return reply({ ok: true })
      case "kamra.api.add_folio_payment":
        return reply({ ok: true })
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
async function opened(locale, bill, query = "") {
  const server = new Server(locale, bill)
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
  await page.getByText("Post a charge").waitFor()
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
