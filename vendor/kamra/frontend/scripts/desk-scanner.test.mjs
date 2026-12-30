// The desk's scanner (lib/deskScanner): "Scan" on the computer that has one, through the small program on that
// same computer, simulated here at 127.0.0.1. What it scans is kept through the endpoints of an uploaded file, as
// it came, and shown. On any computer the documents have no camera and the guest's photo keeps it; on a phone or
// a tablet nothing changes. Without the browser's permission the page never calls the program by itself.
// The real screens in headless Chromium against a stubbed server:
//
//   node --test scripts/desk-scanner.test.mjs
//
// KAMRA_CSS=<the built stylesheet> gives the pages their looks, to take pictures of them.

import assert from "node:assert/strict"
import fs from "node:fs"
import path from "node:path"
import { after, afterEach, before, test } from "node:test"
import { build } from "esbuild"
import { chromium } from "playwright"
import { viteGlob } from "./esbuild-vite-glob.mjs"

const SRC = path.resolve(import.meta.dirname, "../src")
const ORIGIN = "https://kamra.test"
const PROGRAM = "http://127.0.0.1:47931"
const RES = "RES-T-0001"
const JPG = Buffer.from("/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDABsSFBcUERsXFhceHBsgKEIrKCUlKFE6PTBCYFVlZF9VXVtqeJmBanGQc1tdhbWGkJ6jq62rZ4C8ybqmx5moq6T/2wBDARweHigjKE4rK06kbl1upKSkpKSkpKSkpKSkpKSkpKSkpKSkpKSkpKSkpKSkpKSkpKSkpKSkpKSkpKSkpKSkpKT/wAARCAAFAAgDASIAAhEBAxEB/8QAFQABAQAAAAAAAAAAAAAAAAAAAAP/xAAUEAEAAAAAAAAAAAAAAAAAAAAA/8QAFAEBAAAAAAAAAAAAAAAAAAAAA//EABQRAQAAAAAAAAAAAAAAAAAAAAD/2gAMAwEAAhEDEQA/AJgGE//Z", "base64")
/** A made-up document, as large as the scanner makes them. */
const paper = (text) => `data:image/svg+xml,${encodeURIComponent(`<svg xmlns="http://www.w3.org/2000/svg" width="1127" height="758"><rect width="1127" height="758" fill="#d6e4ec"/><text x="60" y="120" font-size="48">DOCUMENTO DE PRUEBA</text><text x="60" y="220" font-size="40">${text}</text><text x="60" y="700" font-size="17">Letra pequeña de 1,5 mm: Ley 0000, artículo 0</text></svg>`)}`
const DATA = `data:image/jpeg;base64,${JPG.toString("base64")}`
const ENTRY = `
import { createRoot } from "react-dom/client"
import { MemoryRouter, Route, Routes, useNavigate } from "react-router-dom"
import { AuthProvider } from "./lib/auth"
import CheckInDialog from "./components/CheckInDialog"
import GuestDocuments from "./components/GuestDocuments"
import { IdDocumentField } from "./components/IdDocumentField"
import RegistrationCard from "./screens/RegistrationCard"
import ReservationDetail from "./screens/ReservationDetail"
import NotificationHost from "./components/NotificationHost"
import { initLang } from "./lib/dir"

const docs = { id: { type: null, number: null, place_of_issue: null, issue_date: null, expiry_date: null, status: "none",
  on_file: false, scan_reservation: null, scan_on: null, file: false }, address_proof: { on_file: false }, photo: false,
  used: { count: 0, last_on: null, last_reservation: null }, retention: "Store" }
const kept = { ...docs, id: { ...docs.id, on_file: true, file: true }, address_proof: { on_file: true },
  pictures: { id: "/private/files/id.jpg", address: "/private/files/address.pdf", scan: null } }
const none = () => {}
function Go() { const go = useNavigate(); Object.assign(window, { go: (to: string) => go(to) }); return null }
const SCREENS = {
  checkin: <CheckInDialog reservation="${RES}" onClose={none} onDone={none} />,
  card: <Routes><Route path="/grc/:name" element={<RegistrationCard />} /></Routes>,
  guest: <GuestDocuments guestId="G-1" guestName="José Muñoz" docs={(location.hash ? kept : docs) as never} onSaved={none} />,
  booking: <ReservationDetail row={{ name: "${RES}" }} reload={none} onClose={none} />,
  online: <IdDocumentField method="kamra.public_api.precheckin_upload_id" params={{ token: "t" }} uploaded={false} onUploaded={none} />,
}
initLang().then(() => {
  const root = createRoot(document.getElementById("root")!)
  Object.assign(window, { leave: () => root.unmount() })
  root.render(
    <MemoryRouter initialEntries={["/grc/${RES}"]}>
      <Go /><AuthProvider>{SCREENS[location.search.slice(1) as keyof typeof SCREENS]}</AuthProvider>
    </MemoryRouter>)
  // the app's shell: it stays when a screen closes
  createRoot(document.body.appendChild(document.createElement("div"))).render(<MemoryRouter><AuthProvider><NotificationHost /></AuthProvider></MemoryRouter>)
})
`

let screens, app, browser
const open = []

async function pack(input) {
  const out = await build({
    ...input, bundle: true, write: false, format: "esm", jsx: "automatic", outdir: "out", logLevel: "silent",
    define: {
      "process.env.NODE_ENV": '"development"',
      "import.meta.env": JSON.stringify({ PROD: false, DEV: true, MODE: "test", BASE_URL: "/" }),
    },
    plugins: [viteGlob],
    loader: { ".png": "dataurl", ".svg": "dataurl", ".jpg": "dataurl", ".woff2": "dataurl", ".mp3": "dataurl", ".css": "empty" },
  })
  return out.outputFiles.find((f) => f.path.endsWith(".js")).text
}

before(async () => {
  [screens, app] = await Promise.all([
    pack({ stdin: { contents: ENTRY, resolveDir: SRC, loader: "tsx", sourcefile: "entry.tsx" } }),
    pack({ entryPoints: [path.join(SRC, "main.tsx")] }), // the whole app, as it starts
  ])
  browser = await chromium.launch({ args: ["--use-fake-device-for-media-stream", "--use-fake-ui-for-media-stream"] })
})
after(() => browser?.close())
afterEach(() => Promise.all(open.splice(0).map((p) => p.context().close())))

const LOCALE = {
  currency_symbol: "US$", locale: "es-UY", currency: "USD", tax_label: "IVA", tax_id_label: "RUT", tax_rates: [0, 10, 22],
  id_types: ["Passport"], id_type_hints: {}, payment_modes: ["Cash"], card_payment_modes: [], virtual_card_payment_mode: "",
  instant_payment_modes: [], outlet_payment_modes: ["Cash"], default_nationality: "Uruguayan", adult_age: 18, minor_ids: "foreign",
  fnb_tax_rate: 22, fnb_charge_words: [], desk_pages: [],
  integrations: { payment_gateways: [], tax_return: false, verify_tax_id: false, verify_guest_id: false },
}
const STAY = { name: RES, status: "Confirmed", check_in_date: "2026-12-20", check_out_date: "2026-12-22", nights: 2, adults: 2,
  children: 0, source: "Direct", special_requests: "" }
const PERSON = { age: 40, gender: null, nationality: null, id_type: null, id_number: null }

const flow = (server) => ({
  reservation: { ...STAY, guest: "G-1", guest_name: "José Muñoz", room_type: "RT-1", vip: 0, checked_in_by: null, checked_in_at: null },
  guest: {
    name: "G-1", full_name: "José Muñoz", phone: null, email: null, nationality: "Brazilian", id_type: null, id_number: null,
    id_on_file: false, id_photo_on_file: false, keeps_id_images: true, visa_on_file: false, visa_type: null, id_expiry_date: null,
    id_status: "none", id_used_count: 0, has_photo: false, gender: null, date_of_birth: null, address: "",
    home_nationality: ["Uruguayan", "Uruguay"],
  },
  vocabulary: { id_types: ["Passport"], visa_types: [], visa_section: "Visa", visa_hint: "", visa_number_label: "Visa number",
    visa_photo_label: "Photograph the visa" },
  steps: [{ step_key: "guest_ids", step_type: "confirm", title: "Guest & IDs", instruction: "", prompt_to_guest: "", is_blocking: 0,
    sequence: 1, state: "todo", tip: "", relevant: 1, facts_ok: 0, done_by: null, done_at: null }],
  documents: server.documents, residence: null, invoice_currency: null, missing_required: [], pending_backfill: [], rooms: [], request_presets: [], till: null,
  ids: { ok: false, missing: [], online: false, precheckin_status: "", precheckin_on: null, occupants: server.occupants },
  billing: { payer: "Guest", source: "Direct", channel: null, ota_ref: null, pay_at_hotel: 0, company: null, company_name: null,
    billing_rules: [], group_booking: null, group_name: null, stay_total: 200, advance_paid: 200, balance_due: 0, options: ["Guest"] },
  room: { room: "R-101", room_number: "101", housekeeping_status: "Clean", entire_place: null, room_type_name: "Doble",
    assigned_by: null, assigned_at: null },
  deposit: { applies: false, satisfied: true, security: null, advance: null, security_due: 0, advance_due: 0 },
  grc: { signed: false, card: null },
  keys: { count: 1, cards: "", issued_by: null, adapter: "", adapter_label: "", manual: true },
  stay_info: { guest_wifi_name: "", guest_wifi_password: "", breakfast_hours: "", emergency_number: "", guest_info_note: "",
    checkout_time: "", configured: false },
  room_charges: { allowed: true, recommend_block: false }, records: {},
})
const sheet = (server) => ({
  language: "es", signature: null, money: null, guest_card: null, occupants: server.occupants, documents: server.documents,
  property: { property_name: "Hotel T", logo_url: null, address: "", gstin: null, phone: null, checkin_time: "14:00", checkout_time: "11:00" },
  reservation: { ...STAY, name: server.card, room: "101", room_number: "101", room_type: "DBL", rate_total: 200, advance_paid: 200, company: null,
    booked_by_name: null },
  guest: { guest_id: "G-1", full_name: "José Muñoz", phone: null, email: null, nationality: null, id_type: null, id_number: null,
    address: "", id_file: server.saved.some((s) => s.kind === "id") ? "/private/files/x.jpg" : null, address_proof_file: server.saved.some((s) => s.kind === "address") ? "/private/files/y.jpg" : null },
})
const booking = (server) => ({
  ...STAY, guest: { name: "G-1", full_name: "José Muñoz", phone: null }, channel: null, residence: null, property: "Hotel T", room: null,
  room_type_name: "Double", open_requests: [], occupants: [], night_rates: [], checkin_backfill: [], booker: null, cancellation: null,
  group: null, warnings: {}, actions: {}, security_deposit: null, money: { total: 200, paid: 200, due: 0, source: "booking", has_folio: true },
  id_document: server.saved.length || server.documents.some((d) => !d.row && !d.guest) ? "/private/files/x.jpg" : null, documents: server.documents,
})

/** A screen. `mark`: this browser is the desk's scanner's. `permission`: on reaching this computer's programs ("none": a
 *  browser without it). `signIn`: the whole app at that address, with nobody signed in. `program`: what it answers to a scan, or "off"; `prints`: it also prints. `touch`: a phone. */
async function show(screen, { mark = true, permission = "prompt", program = {}, touch = false, occupants, documents = [], roles = ["Front Desk"], signIn, width = 1280, height = 900 } = {}) {
  const context = await browser.newContext({ viewport: { width: touch ? 390 : width, height }, hasTouch: touch, isMobile: touch })
  await context.addInitScript(({ mark, permission }) => {
    localStorage.setItem("kamra-lang", "es")
    localStorage.setItem("kamra_property", "Hotel T")
    if (mark) localStorage.setItem("kamra.deskScanner", "1")
    window.permission = permission
    const query = navigator.permissions.query.bind(navigator.permissions)
    navigator.permissions.query = async (d) => {
      if (d.name !== "loopback-network") return query(d)
      if (window.permission === "none") throw new TypeError("not a permission")
      return { state: window.permission }
    }
  }, { mark, permission })
  const page = await context.newPage()
  open.push(page)
  page.setDefaultTimeout(5000)
  Object.assign(page, { errors: [], saved: [], asked: [], registers: [], removed: [], calls: [], prints: [], program, documents, occupants: occupants ?? [
    { ...PERSON, row: "ROW-1", full_name: "Ana Díaz", has_id: false, exempt: false, id_file: null }] })
  page.on("pageerror", (e) => page.errors.push(String(e)))

  // the program on the computer
  await page.route(`${PROGRAM}/**`, async (route) => {
    const r = route.request()
    page.calls.push({ to: r.method() + " " + new URL(r.url()).pathname, own: r.headers()["x-kamra-escaner"], body: r.postDataJSON() })
    if (page.program === "off") return route.abort("connectionrefused")
    const headers = { "Access-Control-Allow-Origin": ORIGIN, "Access-Control-Expose-Headers": "X-Kamra-Copia, X-Kamra-Hoja" }
    if (r.url().endsWith("/imprimir")) {
      page.prints.push({ ...r.postDataJSON(), saved: page.saved.length })
      await page.program.paper
      return page.program.jam ? route.fulfill({ status: 409, headers, json: { motivo: page.program.jam } }) : route.fulfill({ headers, json: { impresa: true } })
    }
    if (r.method() === "GET") return route.fulfill({ headers, json: { escaner: 1 } })
    await page.program.wait
    if (page.program.motivo) return route.fulfill({ status: 409, headers, json: { motivo: page.program.motivo } })
    const code = page.program.prints && { "X-Kamra-Hoja": `H-${page.calls.length}` } // the first program gives none
    return route.fulfill({ headers: { ...headers, "X-Kamra-Copia": page.program.copy ?? "jose-munoz.jpg", ...code }, contentType: "image/jpeg",
      body: page.program.picture ?? JPG })
  })
  await page.route(`${ORIGIN}/**`, async (route) => {
    const { pathname } = new URL(route.request().url())
    const reply = (message) => route.fulfill({ json: { message } })
    if (pathname === "/app.js") return route.fulfill({ contentType: "text/javascript", body: signIn ? app : screens })
    if (pathname === "/app.css") return route.fulfill({ contentType: "text/css", body: process.env.KAMRA_CSS ? fs.readFileSync(process.env.KAMRA_CSS) : "" })
    if (pathname.startsWith("/socket.io")) return route.abort()
    if (!pathname.startsWith("/api/"))
      return route.fulfill({ contentType: "text/html", body: '<!doctype html><meta name="viewport" content="width=device-width"><link rel="stylesheet" href="/app.css"><div id="root"></div><script type="module" src="/app.js"></script>' })
    const method = pathname.replace("/api/method/", "")
    const sent = () => route.request().postDataJSON()
    switch (method) {
      case "kamra.api.whoami": return signIn ? reply({ user: "Guest", full_name: "Guest", roles: [] })
        : reply({ user: "desk@example.com", full_name: "Desk", roles })
      case "kamra.api.property_locale": return reply(LOCALE)
      case "kamra.checkin.checkin_flow": return reply(flow(page))
      case "kamra.api.registration_card": {
        const card = sent().reservation
        const own = page.cards?.[card]
        await own?.wait
        return reply(sheet({ ...page, ...own, card }))
      }
      case "kamra.api.reservation_detail": return reply(booking(page))
      case "kamra.api.id_document_image": {
        page.asked.push(sent())
        const own = page.papers?.[sent().row]
        await page.hold
        return reply({ data: own ?? page.saved.at(-1)?.picture ?? paper(sent().row ? "Ana" : "José"), captured_on: "2026-12-20" })
      }
      case "kamra.guest_documents.guest_file": return reply(sent().kind === "address"
        ? { data: `data:application/pdf;base64,${Buffer.from("%PDF-1.4").toString("base64")}`, is_image: false }
        : { data: paper(sent().kind), is_image: true })
      case "kamra.id_documents.remove_stay_document":
      case "kamra.guest_documents.remove_guest_file": {
        const which = sent()
        page.removed.push(which)
        page.documents = page.documents.filter((d) => (which.guest ? d.guest !== which.guest || d.kind !== which.kind
          : !!d.guest || d.row !== (which.row ?? null)))
        return reply({ ok: true })
      }
      case "kamra.api.update_occupants": {
        page.registers.push(sent())
        page.occupants = sent().occupants.map((o, i) => ({ ...o, row: o.row ?? `ROW-${i + 1}`, has_id: false, exempt: false }))
        return reply({ rows: page.occupants })
      }
      case "kamra.api.upload_id_document":
      case "kamra.api.upload_guest_document":
      case "kamra.api.upload_occupant_id":
      case "kamra.guest_documents.save_guest_file": {
        const { data, image, ...rest } = sent()
        if (page.refuse) {
          await page.waitForTimeout(300)
          return route.fulfill({ status: 417, json: { _server_messages: JSON.stringify([JSON.stringify({ message: page.refuse })]) } })
        }
        page.saved.push({ to: method.split(".").at(-1), ...rest, picture: data ?? image })
        return reply({ ok: true, file: "/private/files/x.jpg" })
      }
      case "kamra.api.booking_summary_recipient": return reply({ email: null })
      case "kamra_uy.caja.api.movement_for_reservation": return reply({ movement: null })
      default: return reply(null)
    }
  })
  await page.goto(ORIGIN + (signIn ?? `/?${screen}`))
  return page
}

const button = (page, name) => page.getByRole("button", { name, exact: true })
const SCANNING = "Escaneando… No levante la tapa."
async function ready(page, screen) {
  if (screen === "checkin") await page.getByText("Huésped 2").waitFor()
  if (screen === "card") await page.getByText("Registro de ocupantes").waitFor()
  if (screen === "guest") await page.getByText("Comprobante de domicilio", { exact: true }).waitFor()
  if (screen === "booking") await page.getByText("Subir", { exact: true }).first().waitFor()
  await page.waitForTimeout(300)
  assert.deepEqual(page.errors, [])
}
/** What each screen saves, button by button. */
const KEPT = {
  checkin: [
    { nombre: "José Muñoz", tipo: "documento", to: "upload_id_document", reservation: RES },
    { nombre: "José Muñoz", tipo: "visado", to: "save_guest_file", guest: "G-1", kind: "visa" },
    { nombre: "Ana Díaz", tipo: "documento", to: "upload_occupant_id", reservation: RES, row: "ROW-1", kind: "id" },
  ],
  card: [
    { nombre: "José Muñoz", tipo: "documento", to: "upload_guest_document", guest: "G-1", kind: "id", reservation: RES },
    { nombre: "José Muñoz", tipo: "domicilio", to: "upload_guest_document", guest: "G-1", kind: "address", reservation: RES },
    { nombre: "Ana Díaz", tipo: "documento", to: "upload_occupant_id", reservation: RES, row: "ROW-1" },
  ],
  guest: [
    { nombre: "José Muñoz", tipo: "documento", to: "save_guest_file", guest: "G-1", kind: "id" },
    { nombre: "José Muñoz", tipo: "domicilio", to: "save_guest_file", guest: "G-1", kind: "address" },
  ],
  booking: [{ nombre: "José Muñoz", tipo: "documento", to: "upload_id_document", reservation: RES }],
}

for (const screen of Object.keys(KEPT)) {
  test(`${screen}: each document is scanned with its person's name, kept as it came and shown`, async () => {
    const page = await show(screen)
    await ready(page, screen)
    assert.deepEqual(page.calls, []) // nothing asked by itself
    assert.equal(await button(page, "Escanear").count(), KEPT[screen].length)
    for (const [i, { nombre, tipo, ...kept }] of KEPT[screen].entries()) {
      await button(page, "Escanear").first().click()
      await page.locator(`img[src="${DATA}"]`).nth(i).waitFor()
      assert.deepEqual(page.calls.at(-1), { to: "POST /escanear", own: "1", body: { nombre, tipo } })
      assert.deepEqual(page.saved.at(-1), { ...kept, picture: DATA })
      await button(page, "Volver a escanear").nth(i).waitFor()
    }
    assert.equal(page.saved.length, KEPT[screen].length)
    assert.equal(await button(page, "Escanear identificación").count(), 0) // one scan button, not two alike
    await button(page, "Volver a escanear").first().click()
    await page.waitForFunction(() => !document.body.innerText.includes("Escaneando"))
    await page.waitForTimeout(200)
    assert.equal(page.saved.length, KEPT[screen].length + 1)
    assert.deepEqual(page.errors, [])
  })

  test(`${screen}: a computer without the scanner only uploads, and never calls it`, async () => {
    for (const permission of ["prompt", "denied", "none"]) {
      const page = await show(screen, { mark: false, permission })
      await ready(page, screen)
      assert.deepEqual(page.calls, [])
      assert.equal(await button(page, "Escanear").count(), 0)
      assert.equal(await page.getByText("Subir", { exact: true }).count(), KEPT[screen].length + (screen === "guest" ? 1 : 0))
    }
  })
}

test("allowed to reach this computer's programs, the button shows only where the program answers", async () => {
  const page = await show("guest", { mark: false, permission: "granted" })
  await button(page, "Escanear").first().waitFor()
  assert.deepEqual(page.calls.map((c) => c.to), ["GET /estado"])
  const without = await show("guest", { mark: false, permission: "granted", program: "off" })
  await ready(without, "guest")
  assert.equal(await button(without, "Escanear").count(), 0)
})

test("while it scans, its button says so and no other scan starts", async () => {
  let done
  const page = await show("checkin", { program: { wait: new Promise((r) => { done = r }) } })
  await ready(page, "checkin")
  await button(page, "Escanear").first().click()
  assert.equal(await button(page, SCANNING).isDisabled(), true)
  for (const b of await button(page, "Escanear").all()) assert.equal(await b.isDisabled(), true)
  done()
  await button(page, "Volver a escanear").waitFor()
  assert.equal(page.calls.length, 1)
})

const FAILED = "No se pudo escanear. Vuelva a intentarlo; si sigue igual, apague y encienda la impresora."
test("each reason it can fail, in words, and nothing is saved", async () => {
  for (const [motivo, text] of [
    ["ocupado", "Ya hay un escaneo en marcha. Espere a que termine."],
    ["sin_escaner", "No se encuentra el escáner. Compruebe que la impresora esté encendida y conectada."],
    ["cristal_vacio", "No hay ningún documento en el cristal. Colóquelo boca abajo y vuelva a escanear."],
    ["fallo_escaneo", FAILED], ["fallo_recorte", FAILED], ["tarda_demasiado", FAILED],
  ]) for (const screen of motivo === "cristal_vacio" ? Object.keys(KEPT) : ["guest"]) {
    const page = await show(screen, { program: { motivo } })
    await ready(page, screen)
    await button(page, "Escanear").last().click()
    await page.getByText(text).waitFor()
    assert.deepEqual(page.saved, [])
    assert.equal(await button(page, "Escanear").last().isEnabled(), true)
  }
})

test("the program is off, or the browser does not let the page reach it", async () => {
  const OFF = "El programa del escáner no está en marcha en esta computadora. Reiníciela; mientras tanto, escanee con el icono del escritorio y use «Subir»."
  const DENIED = "El navegador no deja usar el escáner. Pulse el icono a la izquierda de la dirección, permita el acceso a otras aplicaciones de este dispositivo y recargue la página."
  for (const [permission, text] of [["granted", OFF], ["none", OFF], ["denied", DENIED]]) {
    const page = await show("guest", { permission, program: "off" })
    await button(page, "Escanear").first().click()
    await page.getByText(text).waitFor()
  }
})

const NO_COPY = "La imagen quedó guardada en Kamra, pero no se pudo guardar la copia en esta computadora."
test("a copy the computer could not keep is said; the scan is saved all the same", async () => {
  for (const screen of Object.keys(KEPT)) {
    const page = await show(screen, { program: { copy: "" } })
    await ready(page, screen)
    await button(page, "Escanear").last().click()
    await page.getByText(NO_COPY).waitFor()
    await page.waitForTimeout(300)
    assert.equal(await page.getByText(NO_COPY).count(), 1)
    assert.equal(page.saved.length, 1)
  }
})

test("an extra guest needs a name to be scanned; what is typed while it scans is kept", async () => {
  let done
  const page = await show("checkin", { occupants: [], program: { copy: "", wait: new Promise((r) => { done = r }) } })
  await ready(page, "checkin")
  assert.equal(await button(page, "Escanear").last().isDisabled(), true)
  await page.getByPlaceholder("Nombre completo").fill("Zoë Gil")
  await button(page, "Escanear").last().click()
  await button(page, SCANNING).waitFor()
  await page.getByPlaceholder("Número de documento de identidad").fill("AB123")
  done()
  await page.locator(`img[src="${DATA}"]`).waitFor()
  assert.equal(page.occupants[0].id_number, "AB123")
  assert.equal(await page.getByPlaceholder("Número de documento de identidad").inputValue(), "AB123")
  assert.equal(page.saved[0].row, "ROW-1")
  await page.getByText(NO_COPY).waitFor()
})

test("a new guest's scan that cannot be kept is said, on their card", async () => {
  const page = await show("checkin", { occupants: [] })
  page.refuse = "No se pudo leer esa imagen."
  await ready(page, "checkin")
  await page.getByPlaceholder("Nombre completo").fill("Zoë Gil")
  await button(page, "Escanear").last().click()
  await page.waitForTimeout(900)
  assert.equal(await page.getByText(page.refuse).count(), 1)
  page.refuse = null
  await button(page, "Escanear").last().click()
  await page.locator(`img[src="${DATA}"]`).waitFor()
  assert.deepEqual(page.occupants.map((o) => [o.row, o.full_name]), [["ROW-1", "Zoë Gil"]])
})

test("the guest cannot be changed while their document scans", async () => {
  for (const [screen, name] of [["checkin", "¿No es el huésped correcto?"], ["booking", "Cambiar huésped"]]) {
    let done
    const page = await show(screen, { program: { wait: new Promise((r) => { done = r }) } })
    await ready(page, screen)
    await button(page, "Escanear").first().click()
    await button(page, SCANNING).waitFor()
    assert.equal(await button(page, name).isDisabled(), true, screen)
    done()
    await button(page, "Volver a escanear").waitFor()
    assert.equal(await button(page, name).isEnabled(), true, screen)
  }
})

test("another stay's registration card does not show the document just scanned", async () => {
  const page = await show("card")
  await ready(page, "card")
  await button(page, "Escanear").first().click()
  await page.locator(`img[src="${DATA}"]`).waitFor()
  await page.evaluate(() => window.go("/grc/RES-T-0002"))
  await page.getByText("RES-T-0002").first().waitFor()
  assert.equal(await page.locator(`img[src="${DATA}"]`).count(), 0)
})

test("from one stay's registration card to another: each asks for its own documents, and shows and saves its own guests", async () => {
  const OTHER = "RES-T-0002"
  const guest = (row, full_name) => ({ ...PERSON, row, full_name, id_type: "Passport", id_number: row, id_file: `/private/files/${row}.jpg` })
  const page = await show("card", { occupants: [guest("ROW-1", "Ana Díaz")] })
  const names = () => page.getByPlaceholder("Nombre completo").evaluateAll((all) => all.map((i) => i.value))
  const held = () => { let go; return [new Promise((r) => { go = r }), () => go()] }
  let [wait, answer] = held()
  page.cards = { [OTHER]: { occupants: [guest("ROW-9", "Bea Paz")], wait } }
  await ready(page, "card")
  assert.deepEqual(await names(), ["Ana Díaz"])
  await page.evaluate((to) => window.go(`/grc/${to}`), OTHER)
  await page.waitForTimeout(300)
  assert.deepEqual(await names(), []) // nobody's until its own answer comes
  answer()
  await ready(page, "card")
  assert.deepEqual(await names(), ["Bea Paz"])
  assert.deepEqual(page.asked.map((a) => [a.reservation, a.row]), [[RES, "ROW-1"], [OTHER, "ROW-9"]])

  // back to the first, whose answer is late, and on to the second again
  ;[wait, answer] = held()
  page.cards[RES] = { wait }
  delete page.cards[OTHER].wait
  await page.evaluate((to) => window.go(`/grc/${to}`), RES)
  await page.waitForTimeout(200)
  await page.evaluate((to) => window.go(`/grc/${to}`), OTHER)
  await ready(page, "card")
  answer()
  await page.waitForTimeout(300)
  assert.deepEqual(await names(), ["Bea Paz"])
  await page.getByRole("button", { name: "Guardar registro", exact: true }).click()
  await page.waitForTimeout(300)
  assert.deepEqual(page.registers.map((r) => [r.reservation, r.occupants.map((o) => o.full_name)]), [[OTHER, ["Bea Paz"]]])
  assert.deepEqual(page.errors, [])
})

test("an occupant removed from the register takes their picture with them, and the next one keeps their own", async () => {
  const guest = (row, full_name) => ({ ...PERSON, row, full_name, id_type: "Passport", id_number: row, id_file: `/private/files/${row}.jpg` })
  const page = await show("card", { occupants: [guest("ROW-1", "Ana Díaz"), guest("ROW-2", "Bea Paz")] })
  page.papers = { "ROW-1": paper("Ana"), "ROW-2": paper("Bea") }
  const names = () => page.getByPlaceholder("Nombre completo").evaluateAll((all) => all.map((i) => i.value))
  const pictures = () => page.locator("figure img").evaluateAll((all) => all.map((i) => i.src))
  await ready(page, "card")
  assert.deepEqual(await pictures(), [paper("Ana"), paper("Bea")])
  let answer
  page.hold = new Promise((r) => { answer = r }) // any picture asked for from now on is late
  await page.getByRole("button", { name: "Eliminar ocupante" }).first().click()
  assert.deepEqual([await names(), await pictures()], [["Bea Paz"], [paper("Bea")]])
  // two new rows, not saved yet: the one that stays is the one that was not removed
  await page.getByRole("button", { name: "Agregar ocupante" }).click()
  await page.getByRole("button", { name: "Agregar ocupante" }).click()
  await page.getByPlaceholder("Nombre completo").nth(1).fill("Carla Sosa")
  await page.getByPlaceholder("Nombre completo").nth(2).fill("Dino Vera")
  await page.getByRole("button", { name: "Eliminar ocupante" }).nth(1).click()
  await page.getByRole("button", { name: "Guardar registro", exact: true }).click()
  await page.waitForTimeout(300)
  assert.deepEqual([await names(), await pictures()], [["Bea Paz", "Dino Vera"], [paper("Bea")]])
  assert.deepEqual(Object.keys(page.registers[0].occupants[1]).includes("uid"), false)
  answer()
  assert.deepEqual(page.asked.map((a) => a.row), ["ROW-1", "ROW-2"])
  assert.deepEqual(page.errors, [])
})

test("what is typed, added or removed while the register saves stays as it was left", async () => {
  const guest = (row, full_name) => ({ ...PERSON, row, full_name, id_type: "Passport", id_number: row, id_file: null })
  const page = await show("card", { occupants: [guest("ROW-1", "Ana Díaz"), guest("ROW-2", "Bea Paz")] })
  let answer
  const late = new Promise((r) => { answer = r })
  await page.route(`${ORIGIN}/api/method/kamra.api.update_occupants`, async (route) => {
    page.registers.push(route.request().postDataJSON())
    if (page.registers.length === 1) await late
    // as the server does: every row comes back with another name
    return route.fulfill({ json: { message: { rows: page.registers.at(-1).occupants.map((o, i) => ({ ...o, row: `NEW-${i + 1}` })) } } })
  })
  const names = () => page.getByPlaceholder("Nombre completo").evaluateAll((all) => all.map((i) => i.value))
  await ready(page, "card")
  await page.getByRole("button", { name: "Guardar registro", exact: true }).click()
  await page.getByRole("button", { name: "Eliminar ocupante" }).first().click()
  await page.getByPlaceholder("Nombre completo").first().fill("Bea Paz Ruiz")
  await page.getByRole("button", { name: "Agregar ocupante" }).click()
  await page.getByPlaceholder("Nombre completo").nth(1).fill("Dino Vera")
  answer()
  await page.getByRole("button", { name: "Guardar registro", exact: true }).click() // enabled again once it has answered
  await page.waitForTimeout(300)
  assert.deepEqual(await names(), ["Bea Paz Ruiz", "Dino Vera"])
  assert.deepEqual(page.registers[1].occupants.map((o) => [o.row, o.full_name]), [["NEW-2", "Bea Paz Ruiz"], [undefined, "Dino Vera"]])
  assert.deepEqual(page.errors, [])
})

test("closed while it scans: no errors, and nothing is saved", async () => {
  for (const screen of Object.keys(KEPT)) for (const which of ["first", "last"]) {
    let done
    const page = await show(screen, { program: { wait: new Promise((r) => { done = r }) } })
    await ready(page, screen)
    await button(page, "Escanear")[which]().click()
    await button(page, SCANNING).waitFor()
    await page.evaluate(() => window.leave())
    done()
    await page.waitForTimeout(400)
    assert.deepEqual(page.saved, [], screen)
    assert.deepEqual(page.errors, [])
  }
})

// "Scan" also prints: only what is already kept, once, and nobody waits for the printer.
const NOTICE = { printing: "Guardado. Se está imprimiendo.", sent: "Guardado y enviado a la impresora.", failed: "Guardado, pero no se imprimió." }

for (const screen of Object.keys(KEPT)) {
  test(`${screen}: each scan is printed once, after it is kept; an upload is not`, async () => {
    const page = await show(screen, { program: { prints: true } })
    await ready(page, screen)
    for (const i of KEPT[screen].keys()) {
      await button(page, "Escanear").first().click()
      await page.waitForFunction((n) => document.querySelectorAll('[role="status"]').length === n, i + 1)
      await button(page, "Volver a escanear").nth(i).waitFor()
    }
    await page.waitForTimeout(300)
    assert.deepEqual(page.prints.map(({ vez, saved }) => [vez, saved]), KEPT[screen].map((_, i) => [1, i + 1]))
    assert.equal(new Set(page.prints.map((p) => p.codigo)).size, KEPT[screen].length)
    await page.locator('input[type="file"]').first().setInputFiles({ name: "x.jpg", mimeType: "image/jpeg", buffer: JPG })
    await page.waitForTimeout(600)
    assert.equal(page.saved.length, KEPT[screen].length + 1)
    assert.equal(page.prints.length, KEPT[screen].length)
    assert.deepEqual(page.errors, [])
  })

  test(`${screen}: a scan that is not kept, or whose screen closed, is not printed`, async () => {
    const page = await show(screen, { program: { prints: true } })
    await ready(page, screen)
    page.refuse = "Sin sitio"
    await button(page, "Escanear").first().click()
    await page.getByText("Sin sitio").first().waitFor()
    await page.waitForTimeout(200)
    let done
    const closed = await show(screen, { program: { prints: true, wait: new Promise((r) => { done = r }) } })
    await ready(closed, screen)
    await button(closed, "Escanear").first().click()
    await button(closed, SCANNING).waitFor()
    await closed.evaluate(() => window.leave())
    done()
    await closed.waitForTimeout(400)
    for (const p of [page, closed]) assert.deepEqual([p.prints, p.saved, await p.getByText(/^Guardad/).count()], [[], [], 0])
  })
}

test("another stay opened while it scans: the sheet does not come out", async () => {
  let done
  const page = await show("card", { program: { prints: true, wait: new Promise((r) => { done = r }) } })
  await ready(page, "card")
  await button(page, "Escanear").first().click()
  await button(page, SCANNING).waitFor()
  await page.evaluate(() => window.go("/grc/RES-T-0002"))
  await page.getByText("RES-T-0002").first().waitFor()
  done()
  await page.waitForTimeout(500)
  assert.deepEqual(page.prints, [])
})

test("the first version of the program: everything as before, and no word of printing", async () => {
  const page = await show("guest")
  await ready(page, "guest")
  await button(page, "Escanear").first().click()
  await button(page, "Volver a escanear").waitFor()
  await page.waitForTimeout(300)
  assert.deepEqual(page.calls.map((c) => c.to), ["POST /escanear"])
  assert.equal(await page.getByText(/impri/i).count(), 0)
  assert.deepEqual(page.errors, [])
})

test("printing: it says so without holding the desk, prints again when asked, and says what is wrong", async () => {
  let paper
  const page = await show("guest", { program: { prints: true, paper: new Promise((r) => { paper = r }) } })
  await ready(page, "guest")
  await button(page, "Escanear").first().click()
  await page.getByText(NOTICE.printing).waitFor()
  assert.equal(await button(page, "Imprimir otra vez").count(), 0)
  assert.equal(await button(page, "Escanear").isEnabled(), true) // the next one can be scanned meanwhile
  await page.evaluate(() => window.leave()) // and the screen closed
  paper()
  await page.getByText(NOTICE.sent).waitFor()
  for (const [jam, said] of [["sin_papel", "La impresora no tiene papel."], ["apagada", "Revise que la impresora esté encendida y conectada."],
    ["parada", "La impresora está en pausa en esta computadora: reanúdela en los ajustes de impresoras."],
    ["sin_impresora", "Esta computadora no tiene ninguna impresora instalada."],
    ["varias_impresoras", "Esta computadora tiene varias impresoras: elija una como predeterminada en los ajustes de impresoras."],
    ["fallo_impresion", "Revise la impresora y vuelva a imprimir."],
    ["caducado", "Pasó demasiado tiempo: para imprimirlo, vuelva a escanearlo."]]) {
    page.program = { prints: true, jam }
    await button(page, "Imprimir otra vez").click()
    await page.getByText(said).waitFor()
    await page.getByText(NOTICE.failed).waitFor()
  }
  assert.equal(await button(page, "Imprimir otra vez").count(), 0) // too late: scan it again
  assert.deepEqual(page.prints.map((p) => [p.codigo, p.vez]), [1, 2, 3, 4, 5, 6, 7, 8].map((n) => ["H-1", n]))
  await button(page, "Descartar").click()
  assert.equal(await page.getByRole("status").count(), 0)
  assert.deepEqual(page.errors, [])
})

test("while it scans, the step and the form that would drop it wait", async () => {
  for (const [screen, names] of [["checkin", ["Listo, continuar", "Saltar", "Ir al check-in"]], ["guest", ["Guardar documentos"]]]) {
    let done
    const page = await show(screen, { program: { wait: new Promise((r) => { done = r }) } })
    await ready(page, screen)
    if (screen === "guest") await page.locator("input").nth(1).fill("AB123")
    for (const name of names) assert.equal(await button(page, name).isEnabled(), true, name)
    await button(page, "Escanear").first().click()
    await button(page, SCANNING).waitFor()
    for (const name of names) assert.equal(await button(page, name).isDisabled(), true, name)
    done()
    await button(page, "Volver a escanear").waitFor()
    for (const name of names) assert.equal(await button(page, name).isEnabled(), true, name)
  }
})

test("on a computer the guest's photo opens the camera, and no document offers it", async () => {
  for (const mark of [true, false]) {
    for (const screen of Object.keys(KEPT)) {
      const page = await show(screen, { mark })
      await ready(page, screen)
      for (const name of ["Foto de la identificación", "Agregar foto", "Capturar"])
        assert.equal(await page.getByText(name, { exact: true }).count(), 0, `${screen}: ${name}`)
      const photos = button(page, screen === "guest" ? "Tomar foto" : "Foto")
      assert.equal(await photos.count(), { checkin: 2, card: 0, guest: 1, booking: 0 }[screen], screen)
      if (screen !== "guest") assert.equal(await page.getByText("Tomar foto").count(), 0)
      for (let i = 0; i < await photos.count(); i++) {
        await photos.nth(i).click()
        const camera = page.getByRole("dialog").filter({ has: page.locator("video") }).last()
        await camera.waitFor()
        await camera.getByRole("button", { name: "Cerrar" }).click()
        await camera.waitFor({ state: "detached" })
      }
    }
  }
})

test("on a phone everything stays: the camera, and no scanner even if marked", async () => {
  const was = {
    checkin: { "Foto": 2, "Foto de la identificación": 1, "Agregar foto": 2, "Escanear identificación": 2 },
    card: { "Capturar": 2, "Capturar documento": 1 },
    guest: { "Tomar foto": 3, "Subir": 3 },
    booking: { "Agregar foto": 1 },
  }
  for (const [screen, texts] of Object.entries(was)) {
    const page = await show(screen, { touch: true, permission: "granted" })
    await page.getByText(Object.keys(texts)[0], { exact: true }).first().waitFor()
    await page.waitForTimeout(300)
    for (const [text, n] of Object.entries(texts)) assert.equal(await page.getByText(text, { exact: true }).count(), n, `${screen}: ${text}`)
    assert.equal(await button(page, "Escanear").count(), 0)
    assert.deepEqual(page.calls, [])
  }
})

test("the guest's own page stays as it was, on any computer", async () => {
  const page = await show("online", { permission: "granted" })
  await button(page, "Agregar foto").waitFor()
  assert.equal(await button(page, "Escanear").count() + await button(page, "Subir").count(), 0)
})

test("?escaner=1 marks this browser before signing in and leaves the address; ?escaner=0 undoes it", async () => {
  const marked = (page) => page.evaluate(() => localStorage.getItem("kamra.deskScanner"))
  const page = await show(null, { mark: false, signIn: "/?escaner=1" })
  await page.waitForURL(/\/login/)
  assert.equal(new URL(page.url()).searchParams.has("escaner"), false)
  assert.equal(await marked(page), "1")
  await page.goto(`${ORIGIN}/login?escaner=0&x=1`)
  await page.waitForFunction(() => location.search === "?x=1")
  assert.equal(await marked(page), null)
  assert.deepEqual(page.calls, [])
})

const FILED = [
  { kind: "id", person: "José Muñoz", row: null, guest: null, file: "f1" },
  { kind: "visa", person: "José Muñoz", row: null, guest: "G-1", file: "f2" },
  { kind: "address", person: "José Muñoz", row: null, guest: "G-1", file: "f3" },
  { kind: "id", person: "Ana Díaz", row: "ROW-1", guest: null, file: "f4" },
]
const width = (picture) => picture.evaluate((el) => el.getBoundingClientRect().width)

test("check-in: a document on file opens in large, at its real size, and Escape closes only it", async () => {
  const page = await show("checkin", { mark: false, documents: FILED, width: 800, height: 700 })
  await ready(page, "checkin")
  await page.addStyleTag({ content: "body > [role=dialog] { position: fixed; inset: 0 } body > [role=dialog] > * { position: absolute; top: 12px; right: 12px } body > [role=dialog] > img { left: 50%; top: 50% }" })
  const phone = page.locator('input[type="tel"], input[inputmode="tel"]').first()
  await phone.fill("99123456")
  assert.equal(await page.locator("figure img").count(), 3) // the guest's ID and visa, and the occupant's ID
  const small = page.getByRole("button", { name: "Documento de identidad · Ana Díaz", exact: true })
  await small.click()
  const large = page.getByRole("dialog", { name: "Documento de identidad · Ana Díaz" })
  const picture = large.locator("img")
  assert.match(decodeURIComponent(await picture.getAttribute("src")), />Ana</)
  await page.waitForFunction(() => document.querySelector("body > [role=dialog] img")?.style.width)
  assert.equal(Math.round(await width(picture)), 776) // all that fits
  await picture.click()
  assert.equal(Math.round(await width(picture)), 1127) // its real size
  const at = await picture.boundingBox()
  await page.mouse.move(400, 350)
  await page.mouse.down()
  await page.mouse.move(300, 350, { steps: 4 })
  await page.mouse.up()
  assert.equal(Math.round((await picture.boundingBox()).x - at.x), -100) // moved, not closed
  await page.mouse.wheel(0, -300)
  await page.waitForFunction(() => document.querySelector("body > [role=dialog] img").getBoundingClientRect().width > 1500)
  await page.keyboard.press("Escape")
  await large.waitFor({ state: "detached" })
  assert.equal(await phone.inputValue(), "99123456") // the check-in goes on, with what was typed
  assert.equal(await small.evaluate((el) => el === document.activeElement), true)
  for (const close of [() => page.getByRole("button", { name: "Cerrar", exact: true }).last().click(), () => page.mouse.click(400, 5)]) {
    await small.click()
    await large.waitFor()
    await page.waitForFunction(() => document.querySelector("body > [role=dialog] img")?.style.width)
    await close()
    await large.waitFor({ state: "detached" })
  }
  assert.equal(await phone.inputValue(), "99123456")
  assert.deepEqual(page.errors, [])
})

test("booking: each document on file is there with its name and whose it is; a PDF opens in another tab", async () => {
  const page = await show("booking", { mark: false, documents: FILED })
  for (const name of ["Documento de identidad del huésped", "Visado · José Muñoz", "Documento de identidad · Ana Díaz"]) {
    await page.getByRole("button", { name, exact: true }).click()
    await page.getByRole("dialog", { name, exact: true }).waitFor()
    await page.keyboard.press("Escape")
    await page.getByRole("dialog", { name, exact: true }).waitFor({ state: "detached" })
  }
  const tab = page.context().waitForEvent("page")
  await page.getByRole("button", { name: "Comprobante de domicilio · José Muñoz (PDF)", exact: true }).click()
  await tab
  assert.equal(await page.locator("body > [role=dialog]").count(), 0)
  assert.deepEqual(page.errors, [])
  // who may not open them is told of none by the server, and sees none
  const without = await show("booking", { mark: false })
  await ready(without, "booking")
  assert.equal(await without.locator("figure").count(), 0)
})

test("registration card: the visa, and the ID handed in at the check-in, open from its documents", async () => {
  const page = await show("card", { mark: false, documents: FILED, touch: true })
  await ready(page, "card")
  for (const name of ["Documento de identidad · José Muñoz", "Visado · José Muñoz"]) {
    await page.getByRole("button", { name, exact: true }).tap()
    await page.getByRole("dialog", { name, exact: true }).waitFor()
    await page.getByRole("button", { name: "Cerrar", exact: true }).tap()
    await page.getByRole("dialog", { name, exact: true }).waitFor({ state: "detached" })
  }
  assert.deepEqual(page.errors, [])
})

const DELETE = "Eliminar documento"
/** Each document a screen opens in large, and what deleting it asks of the server. */
const DELETED = {
  checkin: [
    ["Documento de identidad · José Muñoz", { reservation: RES, file: "f1" }, "en la reserva " + RES],
    ["Visado · José Muñoz", { guest: "G-1", kind: "visa", file: "f2" }, "en la ficha del huésped"],
    ["Documento de identidad · Ana Díaz", { reservation: RES, row: "ROW-1", file: "f4" }, "en la reserva " + RES],
  ],
  booking: [
    ["Documento de identidad del huésped", { reservation: RES, file: "f1" }, "en la reserva " + RES],
    ["Visado · José Muñoz", { guest: "G-1", kind: "visa", file: "f2" }, "en la ficha del huésped"],
    ["Documento de identidad · Ana Díaz", { reservation: RES, row: "ROW-1", file: "f4" }, "en la reserva " + RES],
  ],
  card: [["Visado · José Muñoz", { guest: "G-1", kind: "visa", file: "f2" }, "en la ficha del huésped"]],
  "guest#kept": [["Documento de identidad", { guest: "G-1", kind: "id", file: "/private/files/id.jpg" }, "en la ficha del huésped"]],
}

test("only the admin can delete a document; Escape and Cancel delete nothing; what is typed stays", async () => {
  for (const [screen, all] of Object.entries(DELETED)) {
    const desk = await show(screen, { mark: false, documents: FILED })
    for (const [name] of all) {
      await desk.getByRole("button", { name, exact: true }).click()
      await desk.getByRole("dialog", { name, exact: true }).waitFor()
      assert.equal(await button(desk, DELETE).count(), 0, `${screen}: ${name}`)
      await desk.keyboard.press("Escape")
    }
    assert.equal(await button(desk, DELETE).count(), 0, screen) // nor next to a PDF

    const page = await show(screen, { mark: false, documents: FILED, roles: ["Hotel Admin"] })
    const typed = screen === "checkin" ? page.locator('input[type="tel"], input[inputmode="tel"]').first() : null
    await typed?.fill("99123456")
    for (const [name, asked, where] of all) {
      const large = page.getByRole("dialog", { name, exact: true })
      const ask = page.getByRole("alertdialog", { name: "¿Eliminar este documento?" })
      await page.getByRole("button", { name, exact: true }).click()
      for (const leave of [() => page.keyboard.press("Escape"), () => ask.getByRole("button", { name: "Cancelar" }).click(),
        () => page.keyboard.press("Enter")]) { // Enter: the one it opens on is Cancel
        await large.getByRole("button", { name: DELETE }).dispatchEvent("click")
        await ask.waitFor()
        assert.match((await ask.innerText()).replaceAll("\u2011", "-"), new RegExp(`de (José Muñoz|Ana Díaz), ${where}`))
        await leave()
        await ask.waitFor({ state: "detached" })
        assert.equal(await large.count(), 1)
      }
      assert.deepEqual(page.removed, [])
      await large.getByRole("button", { name: DELETE }).dispatchEvent("click")
      await ask.getByRole("button", { name: DELETE }).click()
      await large.waitFor({ state: "detached" })
      assert.deepEqual(Object.fromEntries(Object.entries(page.removed.pop()).filter(([k, v]) => v != null && (k !== "kind" || asked.kind))), asked)
      await page.getByRole("button", { name, exact: true }).waitFor({ state: "detached" })
    }
    if (typed) assert.equal(await typed.inputValue(), "99123456")
    assert.deepEqual([...desk.errors, ...page.errors], [])
  }
  // a PDF opens in another tab: its button is beside it
  const page = await show("booking", { mark: false, documents: FILED, roles: ["Hotel Admin"] })
  await page.getByRole("button", { name: DELETE }).click()
  await page.getByRole("alertdialog").getByRole("button", { name: DELETE }).click()
  await page.getByRole("button", { name: /PDF/ }).waitFor({ state: "detached" })
  assert.deepEqual(page.removed.map((r) => [r.guest, r.kind]), [["G-1", "address"]])
})
