// An invoice raised on a company over its credit limit: the server refuses it in the
// language of the desk, and the form must still offer the reason that lets it through.
// And a company's payment whose answer is lost: another one is never taken as already there.
// The real Receivables screen runs in headless Chromium against a stubbed server.
//
//   node --test scripts/ar-invoice-credit.test.mjs
//
// Needs this frontend's node_modules and playwright's Chromium. No network.

import assert from "node:assert/strict"
import fs from "node:fs"
import path from "node:path"
import { after, before, describe, test } from "node:test"
import { build } from "esbuild"
import { viteGlob } from "./esbuild-vite-glob.mjs"
import { chromium } from "playwright"

const SRC = path.resolve(import.meta.dirname, "../src")
const ORIGIN = "http://kamra.test"

const ENTRY = `
import { createRoot } from "react-dom/client"
import { MemoryRouter, Route, Routes } from "react-router-dom"
import { AuthProvider } from "./lib/auth"
import Receivables from "./screens/Receivables"
import { initLang } from "./lib/dir"

initLang().then(() => createRoot(document.getElementById("root")!).render(
  <MemoryRouter initialEntries={["/receivables/AR-1"]}>
    <AuthProvider>
      <Routes><Route path="/receivables/:account" element={<Receivables />} /></Routes>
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
  tax_rates: [0, 10, 22], id_types: [], id_type_hints: {}, payment_modes: ["Cash"], card_payment_modes: [],
  instant_payment_modes: [], outlet_payment_modes: ["Cash"], default_nationality: "", adult_age: 18,
  minor_ids: "foreign", fnb_tax_rate: 22, fnb_charge_words: [], desk_pages: [],
  integrations: { payment_gateways: [], tax_return: false, verify_tax_id: false, verify_guest_id: false },
}

const ACCOUNT = {
  account: "AR-1", name: "AR-1", company: "Acme", company_name: "Acme", account_number: "A-1", property: "Hotel T",
  balance: 0, credit_limit: 100, credit_days: 30, overdue: 0, unapplied_credit: 0, restricted: 0,
  not_due: 0, d1_30: 0, d31_60: 0, d61_90: 0, d90p: 0, open_items: [], payments: [], pending_payments: [],
}

// kamra.credit's refusal as each desk reads it
const REFUSAL = {
  en: "Acme - Over the credit limit by US$ 400.00. Credit control blocks this billing. Finance or a Hotel Admin can override it with a reason.",
  es: "Acme - Supera el límite de crédito en US$ 400,00. El control de crédito bloquea esta facturación. Finanzas o un administrador del hotel pueden levantarlo con un motivo.",
  pt: "Acme - Acima do limite de crédito em US$ 400,00. O controle de crédito bloqueia este faturamento. O Financeiro ou um administrador do hotel pode liberar com um motivo.",
}

async function opened(lang) {
  const page = await (await browser.newContext()).newPage()
  page.setDefaultTimeout(5000)
  page.errors = []
  page.sent = []
  page.payments = [] // as the server: a key it has is not posted again
  page.cuts = 0
  page.on("pageerror", (e) => page.errors.push(String(e)))
  await page.addInitScript((l) => {
    localStorage.setItem("kamra-lang", l)
    localStorage.setItem("kamra_property", "Hotel T")
  }, lang)
  await page.route(`${ORIGIN}/**`, (route) => {
    const url = new URL(route.request().url())
    if (url.pathname === "/") {
      return route.fulfill({
        contentType: "text/html",
        body: `<!doctype html><html><body><div id="root"></div><script type="module" src="/app.js"></script></body></html>`,
      })
    }
    if (url.pathname === "/app.js") return route.fulfill({ contentType: "text/javascript", body: bundle })
    if (url.pathname.startsWith("/socket.io")) return route.abort()
    const reply = (message) => route.fulfill({ contentType: "application/json", body: JSON.stringify({ message }) })
    switch (url.pathname.replace("/api/method/", "")) {
      case "kamra.api.whoami":
        return reply({ user: "finance@example.com", full_name: "Finance", roles: ["Finance"] })
      case "kamra.api.property_locale":
        return reply(LOCALE)
      case "kamra.ledger.city_ledger_account":
        return reply({ ...ACCOUNT, payments: page.payments })
      case "kamra.ledger.city_ledger_history":
        return reply({ entries: [] })
      case "kamra.ledger.city_ledger_settle": {
        const { amount, mode, idempotency_key } = route.request().postDataJSON()
        const replay = page.payments.some((p) => p.idempotency_key === idempotency_key)
        if (!replay) page.payments.push({ name: `P${page.payments.length}`, posting_date: "2026-12-10", credit: amount, reference: mode, idempotency_key })
        if (page.cuts-- > 0) return route.abort() // it arrived; what is lost is the answer
        return reply({ payment: "P", balance: 0, applied: [], unapplied: 0, ...(replay ? { idempotent_replay: true } : {}) })
      }
      case "kamra.receivables.create_ar_invoice": {
        const body = route.request().postDataJSON()
        page.sent.push(body.credit_override_reason ?? null)
        if (body.credit_override_reason) return reply({ invoice_number: "INV-1" })
        return route.fulfill({
          status: 417, contentType: "application/json",
          body: JSON.stringify({
            exc_type: "CreditBlocked",
            _server_messages: JSON.stringify([JSON.stringify({ message: `CREDIT_BLOCKED: ${REFUSAL[lang]}` })]),
          }),
        })
      }
      default:
        return reply(null)
    }
  })
  await page.goto(`${ORIGIN}/`)
  return page
}

const catalog = (lang) => lang === "en" ? {}
  : JSON.parse(fs.readFileSync(path.join(SRC, `i18n/locales/${lang}.json`), "utf8"))

describe("An invoice to a company whose credit is blocked", () => {
  for (const lang of ["en", "es", "pt"]) {
    test(`asks why and goes through, with the desk in ${lang}`, async () => {
      const t = (text) => catalog(lang)[text] ?? text
      const page = await opened(lang)
      await page.getByRole("button", { name: t("New invoice"), exact: true }).click()
        .catch((e) => { throw new Error(page.errors.join("\n") || String(e)) })
      const form = page.getByRole("dialog")
      await form.locator("tbody input").first().fill("Hall")
      await form.locator("tbody input[type=number]").first().fill("500")
      const raise = form.getByRole("button", { name: t("Raise invoice for {v0}").split("{v0}")[0].trim() })
      await raise.click()
      const why = form.getByLabel(t("Override credit control - say why (it is logged)"))
      await why.waitFor()
      assert.equal(await raise.isDisabled(), true)
      assert.equal(await form.getByText(REFUSAL[lang], { exact: true }).count(), 1)  // the sentence, without its code
      await why.fill("Agreed by phone")
      await raise.click()
      await form.waitFor({ state: "detached" })
      assert.deepEqual(page.sent, [null, "Agreed by phone"])
      assert.deepEqual(page.errors, [])
    })
  }
})

test("a company's payment after a cut: what arrived is said before another amount or mode is taken, and pressed again it is; the same one already there is said, and pressed once more it is another", async () => {
  const page = await opened("en")
  const form = page.getByRole("dialog")
  const pay = async (amount, mode = "Cheque", cuts = 0) => {
    page.cuts = cuts
    if (!(await form.count())) await page.getByRole("button", { name: "Record payment", exact: true }).click()
    await form.locator("input[type=number]").first().fill(String(amount))
    await form.locator("select").first().selectOption(mode)
    await form.getByRole("button", { name: "Review payment" }).click()
    await form.getByRole("button", { name: /^Confirm/ }).click()
    const done = form.getByText(/Payment recorded/)
    const said = form.getByText(/This payment was already recorded before the connection dropped/)
    const other = form.getByText(/The earlier payment, from before the connection dropped, was recorded/)
    await done.or(said).or(other).or(form.getByText(/Can't reach Kamra right now/)).waitFor()
    const out = await done.count() ? "recorded" : await said.count() ? "already there" : await other.count() ? "the other is there" : "cut"
    if (out === "recorded") await form.getByRole("button", { name: "Done" }).click()
    return [out, page.payments.map((p) => `${p.reference} ${p.credit}`)]
  }
  assert.deepEqual(await pay(10, "Cheque", 1), ["recorded", ["Cheque 10"]]) // one cut: it goes again by itself, once
  await pay(100, "Cheque", 2)
  assert.deepEqual(await pay(60), ["the other is there", ["Cheque 10", "Cheque 100"]])
  assert.deepEqual(await pay(60), ["recorded", ["Cheque 10", "Cheque 100", "Cheque 60"]])
  await pay(70, "Cheque", 2)
  assert.deepEqual([(await pay(70, "Cash"))[0], page.payments.length], ["the other is there", 4])
  assert.deepEqual((await pay(70, "Cash"))[1].slice(3), ["Cheque 70", "Cash 70"])
  await pay(80, "Cheque", 2)
  assert.deepEqual([(await pay(80))[0], page.payments.length], ["already there", 6])
  assert.equal(await form.locator("input[type=number]").first().inputValue(), "")
  assert.equal(await form.getByRole("button", { name: "Review payment" }).isDisabled(), true)
  await form.locator("li").filter({ hasText: "80" }).first().waitFor() // and it shows among the recent ones
  assert.deepEqual([(await pay(80))[0], page.payments.length], ["recorded", 7])
  assert.deepEqual(page.errors, [])
})
