// The guest who paid with a card of their own declares it on the registration card they sign, naming its
// last 4 digits (kamra.guest_card). While only the guest can say them, neither the check-in step shows the card,
// nor takes a signature, nor does the card print; once written, both say it. Never when there is no such card.
// The real screens in headless Chromium against a stubbed server:
//
//   node --test scripts/guest-card-declaration.test.mjs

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
import { MemoryRouter, Route, Routes } from "react-router-dom"
import { AuthProvider } from "./lib/auth"
import CheckInDialog from "./components/CheckInDialog"
import RegistrationCard from "./screens/RegistrationCard"
import { initLang } from "./lib/dir"

const card = location.search === "?card"
initLang().then(() => createRoot(document.getElementById("root")!).render(
  <MemoryRouter initialEntries={["/grc/${RES}"]}>
    <AuthProvider>
      {card ? <Routes><Route path="/grc/:name" element={<RegistrationCard />} /></Routes>
        : <CheckInDialog reservation="${RES}" onClose={() => {}} onDone={() => {}} />}
    </AuthProvider>
  </MemoryRouter>,
))
`
const ES = (n) => `Declaro bajo juramento que la compra realizada con la tarjeta terminada en ${n}, se hizo bajo mi consentimiento y con la expresa autorización para pagar la presente reserva en el Hotel Roosevelt en Punta del Este.`
const EN = (n) => `I declare under oath that the purchase made with the card ending in ${n} was made with my consent and with express authorization to pay for this booking at Hotel Roosevelt in Punta del Este.`
const PT = (n) => `Declaro sob juramento que a compra realizada com o cartão terminado em ${n} foi feita com o meu consentimento e com expressa autorização para pagar a presente reserva no Hotel Roosevelt, em Punta del Este.`
// what every guest signs, whatever they paid with; and the text the cards signed before the copy of the ID was in it keep
const TERMS = {
  es: "Declaro que los datos anteriores son correctos. Acepto las políticas del hotel sobre la hora de check-out, los daños a la propiedad y los impuestos aplicables. También autorizo que mis datos se conserven en el registro de huéspedes, según lo exige la ley, y que el hotel haga y guarde una copia de mi documento.",
  pt: "Certifico que os detalhes acima estão corretos. Concordo com as políticas do hotel sobre horário de check-out, danos à propriedade e impostos aplicáveis, e autorizo que meus dados sejam mantidos no registro de hóspedes, conforme exigido por lei, e que o hotel faça e guarde uma cópia do meu documento.",
  en: "I certify the above details are correct. I agree to the hotel's policies on check-out time, damage to property and applicable taxes, and consent to my details being kept in the guest register as required by law, and to the hotel making and keeping a copy of my ID document.",
}
// for two or more
const TERMS_PARTY = {
  es: "Declaro que los datos anteriores son correctos. Acepto las políticas del hotel sobre la hora de check-out, los daños a la propiedad y los impuestos aplicables. También autorizo que mis datos se conserven en el registro de huéspedes, según lo exige la ley, y que el hotel haga y guarde una copia de mi documento y de los de mis acompañantes.",
  pt: "Certifico que os detalhes acima estão corretos. Concordo com as políticas do hotel sobre horário de check-out, danos à propriedade e impostos aplicáveis, e autorizo que meus dados sejam mantidos no registro de hóspedes, conforme exigido por lei, e que o hotel faça e guarde uma cópia do meu documento e dos documentos dos meus acompanhantes.",
  en: "I certify the above details are correct. I agree to the hotel's policies on check-out time, damage to property and applicable taxes, and consent to my details being kept in the guest register as required by law, and to the hotel making and keeping copies of my ID document and of those of the guests staying with me.",
}
const TERMS_BEFORE = "Declaro que los datos anteriores son correctos. Acepto las políticas del hotel sobre la hora de check-out, los daños a la propiedad y los impuestos aplicables. También autorizo que mis datos se conserven en el registro de huéspedes según lo exige la ley."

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
    loader: { ".png": "dataurl", ".svg": "dataurl", ".jpg": "dataurl", ".woff2": "dataurl", ".mp3": "dataurl", ".css": "empty" },
  })
  bundle = out.outputFiles.find((f) => f.path.endsWith(".js")).text
  browser = await chromium.launch()
})
after(() => browser?.close())
afterEach(() => Promise.all(open.splice(0).map((p) => p.context().close())))

const byHand = { cards: [], typed: [], by_hand: true, ask: true, pending: false }

function flow(card) {
  return {
    reservation: {
      name: RES, status: "Confirmed", guest: "G-1", guest_name: "Test Guest", room_type: "RT-1",
      check_in_date: "2026-12-20", check_out_date: "2026-12-22", nights: 2, adults: 2, children: 0, vip: 0,
      source: "Direct", special_requests: "", checked_in_by: null, checked_in_at: null,
    },
    guest: {
      name: "G-1", full_name: "Test Guest", phone: null, email: null, nationality: null, id_type: null, id_number: null,
      id_on_file: true, id_expiry_date: null, id_status: "none", id_used_count: 0, has_photo: false, gender: null,
      date_of_birth: null, address: "", home_nationality: ["Uruguayan", "Uruguay"],
    },
    vocabulary: { id_types: [] },
    steps: [{ step_key: "registration_card", step_type: "confirm", title: "Registration card", instruction: "",
      prompt_to_guest: "", is_blocking: 0, sequence: 1, state: "todo", tip: "", relevant: 1, facts_ok: 1,
      done_by: null, done_at: null }],
    residence: null, invoice_currency: null, missing_required: [], pending_backfill: [], rooms: [], request_presets: [],
    till: null,
    ids: { ok: true, missing: [], online: false, precheckin_status: "", precheckin_on: null, occupants: [] },
    billing: {
      payer: "Guest", source: "Direct", channel: null, ota_ref: null, pay_at_hotel: 0, company: null, company_name: null,
      billing_rules: [], group_booking: null, group_name: null, stay_total: 200, advance_paid: 0, balance_due: 0,
      options: ["Guest"],
    },
    room: { room: "R-101", room_number: "101", housekeeping_status: "Clean", entire_place: null, room_type_name: "Doble",
      assigned_by: null, assigned_at: null },
    deposit: { applies: false, satisfied: true, security: null, advance: null, security_due: 0, advance_due: 0 },
    grc: { signed: false, card },
    keys: { count: 1, cards: "", issued_by: null, adapter: "", adapter_label: "", manual: true },
    stay_info: { guest_wifi_name: "", guest_wifi_password: "", breakfast_hours: "", emergency_number: "",
      guest_info_note: "", checkout_time: "", configured: false },
    room_charges: { allowed: true, recommend_block: false }, records: {},
  }
}

function sheet(card, language) {
  return {
    language,
    property: { property_name: "Hotel Roosevelt", logo_url: null, address: "Calle T", gstin: null, phone: null,
      checkin_time: "14:00", checkout_time: "11:00" },
    signature: null, copy: 2, money: null,
    reservation: { name: RES, status: "Confirmed", room: "101", room_number: "101", room_type: "DBL",
      check_in_date: "2026-12-20", check_out_date: "2026-12-22", nights: 2, adults: 2, children: 0, rate_total: 200,
      advance_paid: 200, company: null, booked_by_name: null, source: "Direct", special_requests: null },
    guest: { full_name: "Test Guest", phone: null, email: null, nationality: null, id_type: null, id_number: null, address: "" },
    occupants: [], guest_card: card && { ...card, city: "Punta del Este", can_save: card.can_save ?? true },
  }
}

/** A screen (`card`: the registration card; else the check-in, on its step). `found`: what the gateway answers. */
async function show({ card, screen, language = "es", found, signed }) {
  const context = await browser.newContext()
  await context.addInitScript(() => {
    localStorage.setItem("kamra-lang", "es")
    localStorage.setItem("kamra_property", "Hotel T")
    window.print = () => { window.printed = (window.printed ?? 0) + 1 }
  })
  const page = await context.newPage()
  open.push(page)
  page.setDefaultTimeout(5000)
  page.saved = []
  page.asked = 0
  let now = card
  await page.route(`${ORIGIN}/**`, (route) => {
    const url = new URL(route.request().url())
    if (url.pathname === "/")
      return route.fulfill({ contentType: "text/html", body: '<!doctype html><div id="root"></div><script type="module" src="/app.js"></script>' })
    if (url.pathname === "/app.js") return route.fulfill({ contentType: "text/javascript", body: bundle })
    if (url.pathname.startsWith("/socket.io")) return route.abort()
    const reply = (message) => route.fulfill({ contentType: "application/json", body: JSON.stringify({ message }) })
    switch (url.pathname.replace("/api/method/", "")) {
      case "kamra.api.whoami": return reply({ user: "desk@example.com", full_name: "Desk", roles: ["Front Desk"] })
      case "kamra.checkin.checkin_flow": return reply(flow(now))
      case "kamra.api.registration_card": return reply({ ...sheet(now, language), ...signed })
      case "kamra.guest_card.find_guest_card": page.asked++; now = found; return reply(flow(now))
      case "kamra.guest_card.save_guest_card": {
        const { last4 } = route.request().postDataJSON()
        page.saved.push(last4)
        now = { ...now, cards: last4, typed: last4, ask: false }
        return reply(flow(now))
      }
      default: return reply(null)
    }
  })
  await page.goto(`${ORIGIN}/${screen === "card" ? "?card" : ""}`)
  await page.getByText(screen === "card" ? "Hotel Roosevelt" : "Test Guest").first().waitFor()
  return page
}

const box = (page) => page.getByTestId("guest-card-ask")
const known = (page) => page.getByTestId("guest-card-known")
const text = (page) => page.getByTestId("card-declaration")
const print = (page) => page.getByRole("button", { name: /Imprimir/ })
const digits = (page) => page.getByLabel("Últimos 4 números de la tarjeta")
const save = (page) => box(page).getByRole("button", { name: "Guardar" }).click()

test("the card does not print until the desk writes the digits, and then carries the founder's words", async () => {
  const page = await show({ card: byHand, screen: "card" })
  await box(page).getByText("El huésped pagó con su tarjeta. Pídale los últimos 4 números: van en la hoja que firma.").waitFor()
  assert.equal(await print(page).isDisabled(), true)
  assert.equal(await text(page).innerText(), ES("____")) // Ctrl+P: room to write them by hand, never without the text
  await digits(page).fill("12")
  await save(page)
  await box(page).getByText("Escriba los 4 números.").waitFor()
  assert.deepEqual(page.saved, [])
  await digits(page).fill("4444")
  await save(page)
  await known(page).getByText("La hoja lleva la declaración de la tarjeta terminada en 4444.").waitFor()
  assert.equal(await text(page).innerText(), ES("4444"))
  await print(page).click()
  assert.equal(await page.evaluate(() => window.printed), 1)
  await known(page).getByRole("button", { name: "Pagó con otra tarjeta más" }).click()
  await digits(page).nth(1).fill("5555")
  await save(page)
  await known(page).getByText("terminada en 5555").waitFor()
  assert.deepEqual(page.saved, [["4444"], ["4444", "5555"]])
  assert.deepEqual(await text(page).locator("p").allInnerTexts(), [ES("4444"), ES("5555")])
})

test("it is said once, in the language of the rest of the card", async () => {
  const card = { ...byHand, by_hand: false, ask: false, cards: ["1111"] }
  for (const [language, said] of [["es", ES], ["en", EN], ["pt", PT]]) {
    const page = await show({ card, screen: "card", language })
    assert.equal(await text(page).innerText(), said("1111"))
  }
})

test("the guest also lets the hotel copy their ID, and that of who stays with them; a card signed before it said so keeps its text", async () => {
  const signature = "data:image/gif;base64,R0lGODlhAQABAAAAACwAAAAAAQABAAA="
  const says = async (page, words) => assert.equal(await page.getByText(words, { exact: true }).count(), 1)
  for (const [copy, terms] of [[1, TERMS], [2, TERMS_PARTY]]) {
    for (const language of ["es", "pt", "en"]) await says(await show({ card: null, screen: "card", language, signed: { copy } }), terms[language])
    await says(await show({ card: null, screen: "card", signed: { signature, signed_at_desk: true, copy } }), terms.es)
  }
  await says(await show({ card: null, screen: "card", signed: { signature, signed_at_desk: true, copy: 0 } }), TERMS_BEFORE)
})

test("with no card of the guest's, the card says nothing and prints", async () => {
  const page = await show({ card: null, screen: "card" })
  assert.equal(await print(page).isDisabled(), false)
  assert.equal(await text(page).count() + await box(page).count() + await known(page).count(), 0)
})

test("whoever cannot write the digits still prints it, to fill in by hand", async () => {
  const page = await show({ card: { ...byHand, can_save: false }, screen: "card" })
  assert.equal(await box(page).count(), 0)
  assert.equal(await print(page).isDisabled(), false)
  assert.equal(await text(page).innerText(), ES("____"))
})

const link = (page) => page.getByRole("link", { name: "Abra la tarjeta para mostrar o imprimir" })
const onPaper = (page) => page.getByRole("checkbox")

test("the check-in step waits for the digits before the card is shown or signed", async () => {
  const page = await show({ card: byHand })
  await box(page).waitFor()
  assert.equal(await link(page).count() + await onPaper(page).count() + await page.locator("canvas").count(), 0)
  await digits(page).fill("4444")
  await save(page)
  await known(page).getByText("terminada en 4444").waitFor()
  assert.equal(await link(page).count(), 1)
  assert.equal(await onPaper(page).count(), 1)
})

test("the gateway's digits come by themselves, asked once; a balance is no card", async () => {
  const pending = { ...byHand, pending: true }
  const page = await show({ card: pending, found: { ...byHand, by_hand: false, ask: false, cards: ["1111"] } })
  await known(page).getByText("terminada en 1111").waitFor()
  assert.equal(await link(page).count(), 1)
  assert.equal(page.asked, 1)
  const balance = await show({ card: pending, found: null })
  await link(balance).waitFor()
  assert.equal(await known(balance).count() + await box(balance).count(), 0)
})
