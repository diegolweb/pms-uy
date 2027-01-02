// The folio's gateway refund: "Refund" on a payment the property's gateway
// posted asks the gateway to give (part of) it back with
// kamra.payments.refund_via_gateway. The real FolioView runs in headless
// Chromium against a stubbed server, so what is tested is what the desk sees
// and what the screen sends:
//
//   node --test scripts/folio-gateway-refund.test.mjs
//
// Needs this frontend's node_modules (esbuild comes with vite, playwright is
// a dev dependency) and playwright's Chromium (npx playwright install
// chromium). No network: every request the page makes is answered here.

import assert from "node:assert/strict"
import path from "node:path"
import { after, before, beforeEach, describe, test } from "node:test"
import { build } from "esbuild"
import { viteGlob } from "./esbuild-vite-glob.mjs"
import { chromium } from "playwright"

const SRC = path.resolve(import.meta.dirname, "../src")
const ORIGIN = "http://kamra.test"
const FOLIO = "FOLIO-T-0001"
const GATEWAY_REF = "pay-777"

const ENTRY = `
import { createRoot } from "react-dom/client"
import { MemoryRouter, Route, Routes } from "react-router-dom"
import { AuthProvider } from "./lib/auth"
import FolioView from "./screens/FolioView"
import { initLang } from "./lib/dir"

// Kamra 2.7.10 loads a language's dictionary on demand (lib/locales.ts): as
// main.tsx does, have it in memory before the first paint (HR-183).
initLang().then(() => createRoot(document.getElementById("root")!).render(
  <MemoryRouter initialEntries={["/billing/${FOLIO}"]}>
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

// --- the stubbed server -------------------------------------------------------

function invoice(payments, status = "Open") {
  const paid = payments.reduce((s, p) => s + p.amount, 0)
  return {
    folio: {
      name: FOLIO, property: "Hotel T", status, folio_type: "Guest", invoice_number: null,
      guest_name: "Test Guest", charges: [], payments,
      charges_total: 2000, tax_total: 0, grand_total: 2000, payments_total: paid, balance: 2000 - paid,
    },
    property: {
      name: "Hotel T", legal_name: null, logo_url: null, address: "1 Test St", state: null, gstin: null,
      phone: null, email: null, sac: null, place_of_supply: null, tax_id_label: "Tax ID", tax_note: "",
    },
    stay: { reservation: null, company: null },
    gst_summary: [],
    bill_to: null,
    statutory: null,
    document: {
      title: "Provisional Bill", title_local: null, is_final: false, number: FOLIO, date: "2026-11-19",
      amount_in_words: "", footer: null, service_code_label: null,
    },
    lines: [],
    guest: { name: "Test Guest", phone: null, email: "guest@example.com", nationality: null, address: "", id_type: null },
    summary_by_head: [],
    tax_summary: [],
  }
}

// cash with no reference, a desk card payment with a typed slip number, a
// payment the gateway posted, and a refund the gateway already reported
const PAYMENTS = [
  { payment_kind: "Payment", posting_date: "2026-11-18", mode: "Cash", amount: 300, reference: null },
  { payment_kind: "Payment", posting_date: "2026-11-18", mode: "Card", amount: 200, reference: "4321" },
  { payment_kind: "Advance", posting_date: "2026-11-18", mode: "Card", amount: 1250.5, reference: GATEWAY_REF },
  { payment_kind: "Refund", posting_date: "2026-11-19", mode: "Card", amount: -100, reference: `refund:${GATEWAY_REF}:r1` },
]

const LOCALE = {
  currency_symbol: "$", locale: "en-US", currency: "USD", tax_label: "Tax", tax_id_label: "Tax ID",
  tax_rates: [0, 10], id_types: [], id_type_hints: {}, payment_modes: ["Cash", "Card", "Bank Transfer"],
  instant_payment_modes: [], outlet_payment_modes: ["Cash", "Card"], default_nationality: "", adult_age: 18,
  minor_ids: "foreign", fnb_charge_words: [],
  integrations: { payment_gateways: ["Example Pay"], tax_return: false, verify_tax_id: false, verify_guest_id: false },
}

class Server {
  constructor() {
    this.roles = ["Front Desk"]
    this.payments = PAYMENTS.map((p) => ({ ...p }))
    this.status = "Open"
    // what kamra.payments.gateway_refunds answers
    this.refundable = { gateway: "Example Pay", payments: [{ reference: GATEWAY_REF, amount: 1250.5, left: 1150.5 }] }
    this.refundAsks = []
    this.refundableAsks = 0
    this.unknown = []
    // what folio_invoice adds for a guest in house and for the desk's refund
    this.extra = {}
    this.deskRefunds = []
    this.cuts = 0
    // the answer to each refund_via_gateway, in order; the last one repeats
    this.refundAnswers = [{ status: "pending", message: "Refund asked of the gateway." }]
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
    if (url.pathname.startsWith("/socket.io")) return route.abort()  // no socket: the screen polls
    const method = url.pathname.replace("/api/method/", "")
    const params = JSON.parse(route.request().postData() || "{}")
    const reply = (message) => route.fulfill({ contentType: "application/json", body: JSON.stringify({ message }) })
    switch (method) {
      case "kamra.api.whoami":
        return reply({ user: "desk@example.com", full_name: "Desk", roles: this.roles })
      case "kamra.api.folio_invoice":
        return reply({ ...invoice(this.payments, this.status), ...this.extra })
      case "kamra.api.refund_folio_payment":
        this.deskRefunds.push(params)
        return reply({ ok: true })
      case "kamra.api.add_folio_payment": {
        const { amount, mode, idempotency_key } = params
        const replay = this.payments.some((p) => p.idempotency_key === idempotency_key)
        if (!replay) this.payments.push({ payment_kind: "Payment", posting_date: "2026-11-19", mode, amount, reference: null, idempotency_key })
        if (this.cuts-- > 0) return route.abort("connectionreset") // it arrived; what is lost is the answer
        return reply({ ok: true, ...(replay ? { idempotent_replay: 1 } : {}) })
      }
      case "kamra.api.property_locale":
        return reply(LOCALE)
      case "kamra.languages.enabled_ui_languages":  // Kamra 2.8 (#630): the languages the site offers
        return reply({ enabled: ["en", "es", "pt"] })
      case "kamra.ledger.list_exchange_rates":
        return reply({ business_date: "2026-11-19", rates: [] })
      case "kamra.ledger.list_reason_codes":
        return reply([])
      case "kamra.api.allowance_requests":
        return reply({ requests: [], can_decide: false })
      case "kamra.api.linked_records":
        return reply({
          guest: null, guest_name: null, reservations: [], folios: [], company: null,
          group_booking: null, group_name: null, event: null, event_type: null,
        })
      case "kamra.api.payment_links":  // HR-429: the links sent for this folio
        return reply([])
      case "kamra.payments.gateway_refunds":
        this.refundableAsks++
        return reply(this.refundable)
      case "kamra.payments.refund_via_gateway": {
        this.refundAsks.push(params)
        const answer = this.refundAnswers[Math.min(this.refundAsks.length - 1, this.refundAnswers.length - 1)]
        if (answer.delay) await new Promise((r) => setTimeout(r, answer.delay))
        if (answer.abort) return route.abort("connectionreset")
        if (answer.error) {
          return route.fulfill({
            status: 417, contentType: "application/json",
            body: JSON.stringify({
              exc_type: "ValidationError",
              _server_messages: JSON.stringify([JSON.stringify({ message: answer.error })]),
            }),
          })
        }
        return reply({ status: answer.status, message: answer.message, ...(answer.replay ? { idempotent_replay: 1 } : {}) })
      }
      default:
        this.unknown.push(method)
        return reply(null)
    }
  }
}

async function openFolio(server, { lang = "en" } = {}) {
  const context = await browser.newContext()
  await context.addInitScript((l) => {
    localStorage.setItem("kamra-lang", l)
    localStorage.setItem("kamra_property", "Hotel T")
  }, lang)
  const page = await context.newPage()
  page.setDefaultTimeout(5000)
  page.errors = []
  page.on("pageerror", (e) => page.errors.push(String(e)))
  await page.route(`${ORIGIN}/**`, (route) => server.answer(route))
  page.on("console", (m) => process.env.DEBUG_FOLIO && console.log("console:", m.type(), m.text()))
  await page.goto(`${ORIGIN}/`)
  if (process.env.DEBUG_FOLIO) {
    await page.waitForTimeout(2000)
    console.log("errors:", page.errors, "\nbody:", (await page.content()).slice(0, 1500))
  }
  await page.getByRole("heading", { name: /Payments|Pagos/ }).waitFor()
  return page
}

const row = (page, text) =>
  page.getByRole("listitem").filter({ hasText: text }).filter({ hasNotText: "refund:" })

async function startRefund(page) {
  await row(page, GATEWAY_REF).getByRole("button", { name: "Refund", exact: true }).click()
  return {
    amount: page.getByRole("spinbutton", { name: "Amount" }),
    reason: page.getByRole("textbox", { name: "Refund reason" }),
    submit: page.getByRole("button", { name: /^Refund \$/ }),
  }
}

let pages = []
beforeEach(async () => {
  await Promise.all(pages.map((p) => p.context().close()))
  pages = []
})
async function opened(server, opts) {
  const page = await openFolio(server, opts)
  pages.push(page)
  return page
}

// --- the tests ------------------------------------------------------------------

describe("A guest in house, whose nights come one by one", () => {
  const PAID = [{ row: "row-gw", reference: GATEWAY_REF, mode: "Card", posting_date: "2026-11-18", left: 1150.5 },
    { row: "row-cash", reference: null, mode: "Cash", posting_date: "2026-11-18", left: 300 }]

  test("the link is for what they will owe at check-out, though the bill is in credit today", async () => {
    const server = new Server()
    server.payments = [{ payment_kind: "Advance", posting_date: "2026-11-18", mode: "Cash", amount: 2627, reference: null }]
    server.extra = { at_checkout: { due: 209, credit: 0 }, refundable: PAID }
    const page = await opened(server)
    await page.getByText("Left to pay at check-out").waitFor()
    assert.equal(await page.getByRole("button", { name: /Refund money/ }).count(), 0)
    await page.getByRole("button", { name: "Payment link" }).click()
    assert.equal(await page.getByRole("spinbutton", { name: "Amount" }).inputValue(), "209")
  })

  test("with the platform's virtual card still to charge, the link is only the guest's part (68H)", async () => {
    // what is left at check-out is the card's 250 and the guest's 35 (their money in Caja paid the rest of theirs): the
    // server refuses a link to the guest for the card's part, so it opens with theirs
    const server = new Server()
    server.payments = [{ payment_kind: "Payment", posting_date: "2026-11-18", mode: "Cash", amount: 100, reference: null }]
    server.extra = {
      at_checkout: { due: 285, credit: 0 },
      stay: { reservation: "RES-T-1", status: "Checked In", virtual_card: "Expedia", virtual_card_due: 0, guest_due: 35 },
    }
    const page = await opened(server)
    await page.getByText("Left to pay at check-out").waitFor()
    await page.getByRole("button", { name: "Payment link" }).click()
    assert.equal(await page.getByRole("spinbutton", { name: "Amount" }).inputValue(), "35")
  })

  test("all the guest's part paid, no link is offered, though the card's part is left (68H)", async () => {
    const server = new Server()
    server.payments = [{ payment_kind: "Payment", posting_date: "2026-11-18", mode: "Cash", amount: 100, reference: null }]
    server.extra = {
      at_checkout: { due: 250, credit: 0 },
      stay: { reservation: "RES-T-1", status: "Checked In", virtual_card: "Expedia", virtual_card_due: 0, guest_due: 0 },
    }
    const page = await opened(server)
    await page.getByText("Left to pay at check-out").waitFor()
    assert.equal(await page.getByRole("button", { name: "Payment link" }).count(), 0)
  })

  test("a refund at the desk says which payment it gives back, the gateway's last", async () => {
    const server = new Server()
    server.extra = { at_checkout: { due: 0, credit: 500 }, refundable: PAID }
    const page = await opened(server)
    await page.getByRole("button", { name: /Refund money/ }).click()
    const which = page.getByRole("combobox", { name: "Payment to refund" })
    assert.equal(await which.inputValue(), "row-cash")
    await page.getByPlaceholder(/deposit returned/).fill("paid twice")
    await page.getByRole("button", { name: "Refund", exact: true }).last().click()
    await page.waitForFunction(() => !document.querySelector('[aria-label="Payment to refund"]'))
    const [{ payment_row, amount, mode }] = server.deskRefunds
    assert.deepEqual({ payment_row, amount, mode }, { payment_row: "row-cash", amount: 300, mode: "Cash" })
  })
})

describe("Refund through the gateway on the folio", () => {
  test("only the payment the gateway posted has a Refund button", async () => {
    const server = new Server()
    const page = await opened(server)
    await row(page, GATEWAY_REF).getByRole("button", { name: "Refund", exact: true }).waitFor()
    assert.equal(await page.getByRole("button", { name: "Refund", exact: true }).count(), 1,
      "one Refund button on the folio")
    assert.equal(await row(page, "4321").getByRole("button").count(), 0,
      "a desk payment with a typed reference has none")
    assert.equal(await row(page, "Cash").getByRole("button").count(), 0, "cash has none")
    assert.equal(await page.getByRole("listitem").filter({ hasText: "refund:" }).getByRole("button").count(), 0,
      "a refund row has none")
    assert.deepEqual(server.unknown, [])
    assert.deepEqual(page.errors, [])
  })

  test("no button when the gateway gives nothing back or the folio is closed", async () => {
    const none = new Server()
    none.refundable = { gateway: "Example Pay", payments: [] }
    let page = await opened(none)
    await page.waitForFunction(() => document.body.innerText.includes("pay-777"))
    await page.waitForTimeout(300)
    assert.equal(await page.getByRole("button", { name: "Refund", exact: true }).count(), 0)

    const closed = new Server()
    closed.status = "Closed"
    page = await opened(closed)
    await page.waitForTimeout(300)
    assert.equal(await page.getByRole("button", { name: "Refund", exact: true }).count(), 0)
    assert.equal(closed.refundableAsks, 0, "a closed folio does not ask")

    const housekeeping = new Server()
    housekeeping.roles = ["Housekeeping"]
    page = await opened(housekeeping)
    await page.waitForTimeout(300)
    assert.equal(await page.getByRole("button", { name: "Refund", exact: true }).count(), 0)
    assert.equal(housekeeping.refundableAsks, 0, "who cannot refund does not ask")
  })

  test("an amount above what is left of the payment is refused", async () => {
    const server = new Server()
    const page = await opened(server)
    const form = await startRefund(page)
    assert.equal(await form.amount.inputValue(), "1150.5", "starts on what is left")
    await form.reason.fill("Guest cancelled")
    await form.amount.fill("1200")
    assert.equal(await form.submit.isDisabled(), true)
    assert.equal(await form.amount.getAttribute("aria-invalid"), "true")
    await form.submit.click({ force: true })
    await form.amount.fill("0")
    assert.equal(await form.submit.isDisabled(), true, "nothing to give back")
    await page.waitForTimeout(200)
    assert.equal(server.refundAsks.length, 0, "nothing asked")

    // what is left is fine; the server's own refusal reads as it says it
    server.refundAnswers = [{ error: "Only $50.00 of this payment is left to refund." }]
    await form.amount.fill("1150.5")
    assert.equal(await form.amount.getAttribute("aria-invalid"), "false")
    await form.submit.click()
    await page.getByText("Only $50.00 of this payment is left to refund.").waitFor()
    assert.equal(server.refundAsks.length, 1)
  })

  test("pressing twice asks the gateway once", async () => {
    const server = new Server()
    server.refundAnswers = [{ status: "pending", message: "Refund asked of the gateway.", delay: 400 }]
    const page = await opened(server)
    const form = await startRefund(page)
    await form.amount.fill("100")
    await form.reason.fill("Guest cancelled")
    // two presses in one go, before the screen can re-render between them
    await form.submit.evaluate((b) => { b.click(); b.click() })
    await page.getByText("Refund asked of the gateway.").waitFor()
    await form.submit.click({ force: true, timeout: 1000 }).catch(() => {})
    await page.waitForTimeout(300)
    assert.equal(server.refundAsks.length, 1)
    const [ask] = server.refundAsks
    assert.equal(ask.folio, FOLIO)
    assert.equal(ask.reference, GATEWAY_REF)
    assert.equal(ask.amount, 100)
    assert.equal(ask.reason, "Guest cancelled")
    assert.match(String(ask.idempotency_key), /\S{8,}/)
  })

  test("a retry of the same refund carries the same key, a new refund a new one", async () => {
    const server = new Server()
    server.refundAnswers = [
      { abort: true },                                  // the answer is lost: api.ts retries once
      { error: "The gateway did not answer." },         // the desk sees why…
      { status: "pending", message: "Refund asked of the gateway." },  // …and presses again
      { status: "pending", message: "Refund asked of the gateway." },
    ]
    const page = await opened(server)
    let form = await startRefund(page)
    await form.amount.fill("100")
    await form.reason.fill("Guest cancelled")
    await form.submit.click()
    await page.getByText("The gateway did not answer.").waitFor()
    await form.submit.click()
    await page.getByText("Refund asked of the gateway.").waitFor()
    assert.equal(server.refundAsks.length, 3)
    const keys = server.refundAsks.map((a) => a.idempotency_key)
    assert.equal(new Set(keys).size, 1, "one refund, one key")

    form = await startRefund(page)
    await form.amount.fill("50")
    await form.reason.fill("Second refund")
    await form.submit.click()
    await page.waitForTimeout(300)
    assert.equal(server.refundAsks.length, 4)
    assert.notEqual(server.refundAsks[3].idempotency_key, keys[0], "another refund, another key")
  })

  test("a refund that arrived with its answer lost is said, its form closed or not; another one goes only when asked again", async () => {
    const server = new Server()
    const page = await opened(server)
    await page.setViewportSize({ width: 390, height: 500 })
    const asked = "A refund of $100.00 was already requested before the connection dropped."
    const ask = async (amount, answers) => {
      server.refundAnswers = [...server.refundAsks.map(() => null), ...answers]
      let form = await startRefund(page)
      await form.amount.fill(String(amount))
      await form.reason.fill("Guest cancelled")
      await form.submit.click()
      return form
    }
    const cut = async (amount) => {
      await ask(amount, [{ abort: true }, { abort: true }])
      await page.getByText(/Can't reach Kamra right now/).waitFor()
      await page.getByRole("button", { name: "Cancel", exact: true }).click()
    }
    const last = () => server.refundAsks.at(-1).idempotency_key
    const ok = { status: "pending", message: "Refund asked of the gateway." }

    await cut(100)
    const first = last()
    await ask(100, [{ ...ok, replay: true }])
    const said = page.getByText(/This refund was already made before the connection dropped/)
    await said.waitFor()
    await page.waitForTimeout(700) // it goes there smoothly
    const { y, height } = await said.boundingBox()
    assert.ok(y >= 0 && y + height <= 500, `in sight: ${y} to ${y + height}`)
    assert.equal(await page.getByRole("button", { name: "Cancel", exact: true }).count(), 0, "its form is closed")
    assert.equal(last(), first)
    await ask(100, [ok])
    await page.getByText(ok.message).waitFor()
    assert.notEqual(last(), first, "asked again, it is another")

    await cut(100)
    const second = last()
    const form = await ask(50, [{ status: "rejected", message: asked, replay: true }, ok])
    await page.getByText(asked).waitFor()
    assert.equal(last(), second, "the server decides, by the key")
    await form.submit.click()
    await page.getByText(ok.message).waitFor()
    assert.notEqual(last(), second)

    // one cut, the request repeated by itself: nothing to say
    await ask(30, [{ abort: true }, { ...ok, replay: true }])
    await page.getByText(ok.message).waitFor()
    assert.equal(await page.getByText(/already made before/).count(), 0)
    assert.deepEqual(page.errors, [])
  })

  test("a refund with no answer, its form closed: once it shows on the bill the next is another; until then it is the same one", async () => {
    const server = new Server()
    const page = await opened(server)
    const ok = { status: "pending", message: "Refund asked of the gateway." }
    const silent = { error: "The gateway did not answer." }
    const ask = async (amount, answer) => {
      server.refundAnswers = [...server.refundAsks.map(() => null), answer]
      const form = await startRefund(page)
      await form.amount.fill(String(amount))
      await form.reason.fill("Guest cancelled")
      await form.submit.click()
      await page.getByText(answer.error ?? answer.message).waitFor()
      if (answer.error) await page.getByRole("button", { name: "Cancel", exact: true }).click()
      else await form.submit.waitFor({ state: "detached" })
      return server.refundAsks.at(-1).idempotency_key
    }
    let rows = 1
    const arrives = async (amount) => {
      const reference = `refund:${GATEWAY_REF}:r${++rows}`
      server.payments.push({ payment_kind: "Refund", posting_date: "2026-11-19", mode: "Card", amount: -amount, reference })
      await page.getByText(reference).waitFor({ timeout: 15000 })
    }
    // never reported here, and more than what arrives below: the bill is read again and again while it waits for them
    for (let i = 0; i < 8; i++) await ask(30, ok)

    const first = await ask(100, silent)
    await arrives(100)
    const second = await ask(100, silent)
    assert.notEqual(second, first, "on the bill: the same amount is another refund")
    await arrives(100)
    const third = await ask(60, silent)
    assert.notEqual(third, second, "and another amount too")
    assert.equal(await ask(60, silent), third, "not on the bill: the same refund")
    assert.equal(await ask(70, silent), third, "whatever its amount, for the server to say")
    await arrives(100)
    assert.equal(await ask(60, silent), third, "another one's arrival is not its own")
    await arrives(60)

    // two alike, the first answered and on its way, the second not: the first's arrival is not the second's
    const fourth = await ask(80, ok)
    const fifth = await ask(80, silent)
    assert.notEqual(fifth, fourth)
    await arrives(80)
    assert.equal(await ask(80, silent), fifth, "still the same refund")
    await arrives(80)
    assert.notEqual(await ask(80, ok), fifth)
    assert.deepEqual(page.errors, [])
  })

  test("a refusal keeps what the desk typed while it waited", async () => {
    const server = new Server()
    server.refundAnswers = [{ error: "The gateway did not answer.", delay: 600 }]
    const page = await opened(server)
    const form = await startRefund(page)
    await form.amount.fill("100")
    await form.reason.fill("Guest cancelled")
    await form.submit.click()
    await form.reason.fill("Guest cancelled, asked by phone")
    await page.getByText("The gateway did not answer.").waitFor()
    assert.equal(await form.reason.inputValue(), "Guest cancelled, asked by phone")
  })

  test("the Refund row appears when the gateway reports it", async () => {
    const server = new Server()
    const page = await opened(server)
    const form = await startRefund(page)
    await form.amount.fill("100")
    await form.reason.fill("Guest cancelled")
    await form.submit.click()
    await page.getByText("Refund asked of the gateway.").waitFor()
    // the gateway's payment.refunded lands on the folio a little later
    server.payments.push({
      payment_kind: "Refund", posting_date: "2026-11-19", mode: "Card", amount: -100,
      reference: `refund:${GATEWAY_REF}:r2`,
    })
    server.refundable = { gateway: "Example Pay", payments: [{ reference: GATEWAY_REF, amount: 1250.5, left: 1050.5 }] }
    await page.getByText(`refund:${GATEWAY_REF}:r2`).waitFor({ timeout: 15000 })
    await page.getByText("Refund asked of the gateway.").waitFor({ state: "detached", timeout: 5000 })
    const again = await startRefund(page)
    assert.equal(await again.amount.inputValue(), "1050.5", "what is left now")
  })

  test("in Spanish: the button, the form and what is left", async () => {
    const server = new Server()
    const page = await opened(server, { lang: "es" })
    await row(page, GATEWAY_REF).getByRole("button", { name: "Reembolso", exact: true }).click()
    await page.getByRole("textbox", { name: "Motivo de reembolso" }).fill("Cancela")
    await page.getByRole("spinbutton", { name: "Importe" }).fill("100")
    await page.getByText(/disponibles/).waitFor()
    await page.getByRole("button", { name: /^Reembolsar \$/ }).click()
    await page.getByText("Refund asked of the gateway.").waitFor()
    assert.equal(server.refundAsks.length, 1)
  })
})

describe("Record a payment (HR, J2-2)", () => {
  const amountOf = (page) =>
    page.getByText("Record a payment", { exact: true })
      .locator("xpath=ancestor::*[.//input[@type='number']][1]").locator("input[type=number]").first()

  test("it proposes what is owed, and nothing when the guest has money in their favour", async () => {
    const owes = new Server()  // 2,000 charged, 1,650.50 paid
    assert.equal(await amountOf(await opened(owes)).inputValue(), "349.5")
    const credit = new Server()
    credit.payments = [{ payment_kind: "Payment", posting_date: "2026-11-18", mode: "Cash", amount: 2050, reference: null }]
    // -50 typed in made «Record» refuse it: "The amount must be positive."
    assert.equal(await amountOf(await opened(credit)).inputValue(), "")
  })

  test("paid on its booking, open over the bill (lib/reservationLayer): the old balance is not there to record again, and what the desk typed stays", async () => {
    const server = new Server()
    const page = await opened(server)
    const amount = amountOf(page)
    assert.equal(await amount.inputValue(), "349.5")
    const paidOnTheBooking = async (sum) => {
      server.payments.push({ payment_kind: "Payment", posting_date: "2026-11-19", mode: "Cash", amount: sum, reference: null })
      const read = page.waitForResponse((r) => r.url().includes("kamra.api.folio_invoice"), { timeout: 4000 })
      await page.evaluate(() => window.dispatchEvent(new Event("kamra:changed-here"))) // what the booking's panel says (lib/realtime)
      await read
      await page.waitForTimeout(200)
    }
    await paidOnTheBooking(49.5)
    assert.equal(await amount.inputValue(), "300")
    await amount.fill("120")
    await paidOnTheBooking(10)
    assert.equal(await amount.inputValue(), "120")
    await amount.fill("290")
    await page.getByRole("button", { name: "Record", exact: true }).click()
    await page.waitForTimeout(400)
    assert.equal(await amount.inputValue(), "", "all paid: nothing is proposed")
    assert.deepEqual(page.errors, [])
  })

  test("while a refund is on its way the bill is read again and again: what the desk typed stays, and what is owed is proposed only while nobody typed", async () => {
    const server = new Server()
    const page = await opened(server)
    const amount = amountOf(page)
    const form = await startRefund(page)
    await form.amount.fill("100")
    await form.reason.fill("Guest cancelled")
    await form.submit.click()
    await page.getByText("Refund asked of the gateway.").waitFor()
    const readAgain = async () => {
      await page.waitForResponse((r) => r.url().includes("kamra.api.folio_invoice"), { timeout: 9000 })
      await page.waitForTimeout(200)
      return amount.inputValue()
    }
    const paidElsewhere = (sum) => server.payments.push({ payment_kind: "Payment", posting_date: "2026-11-19", mode: "Cash", amount: sum, reference: null })
    paidElsewhere(49.5)
    assert.equal(await readAgain(), "300", "nobody typed: what is owed now")
    await amount.fill("120")
    paidElsewhere(10)
    assert.equal(await readAgain(), "120", "what was typed")
    await amount.fill("")
    assert.equal(await readAgain(), "", "and a field emptied to type another")

    // recorded: the next one is proposed again
    await amount.fill("90")
    const record = page.getByRole("button", { name: "Record", exact: true })
    await record.click()
    await page.waitForTimeout(400)
    assert.equal(await amount.inputValue(), "200")

    // already recorded before a cut: nothing is left written, nor comes back by itself
    await amount.fill("50")
    server.cuts = 2
    await record.click()
    await page.getByText(/Can't reach Kamra right now/).waitFor()
    await record.click()
    await page.getByText(/This payment was already recorded before the connection dropped/).waitFor()
    assert.equal(await readAgain(), "")
    assert.equal(await record.isDisabled(), true)
    assert.equal(server.payments.filter((p) => p.amount === 50).length, 1)
    assert.deepEqual(page.errors, [])
  })
})
