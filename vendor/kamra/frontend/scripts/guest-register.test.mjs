// The guest register of the Ministry of the Interior (86C), from In House to the portal's answer: who is there already is
// said with one press and can be undone, what is missing is filled in on the line, the file is what the server wrote, byte
// by byte, and nobody counts as registered before the desk says what the portal answered. The real screens run in
// headless Chromium against a stubbed server that keeps the register as kamra_uy.guest_register does:
//
//   node --test scripts/guest-register.test.mjs
//
// Needs this frontend's node_modules (esbuild comes with vite, playwright is a dev dependency) and playwright's Chromium.
// Every guest is invented.

import assert from "node:assert/strict"
import { readFile } from "node:fs/promises"
import path from "node:path"
import { after, afterEach, before, test } from "node:test"
import { build } from "esbuild"
import { viteGlob } from "./esbuild-vite-glob.mjs"
import { chromium } from "playwright"

const SRC = path.resolve(import.meta.dirname, "../src")
const ORIGIN = "http://kamra.test"
const ENTRY = `
import { createRoot } from "react-dom/client"
import { MemoryRouter, Outlet, Route, Routes, useLocation } from "react-router-dom"
import InHouse from "./screens/InHouse"
import GuestRegister from "./screens/GuestRegister"
import { initLang } from "./lib/dir"
import { loadLocale } from "./lib/money"
const Else = () => <p>at {useLocation().pathname + useLocation().search}</p>
Promise.all([initLang(), loadLocale()]).then(() => createRoot(document.getElementById("root")!).render(
  <MemoryRouter initialEntries={["/in-house"]}><Routes><Route element={<Outlet context={{ refreshKey: 0 }} />}>
    <Route path="/in-house" element={<InHouse />} /><Route path="/in-house/register" element={<GuestRegister />} />
    <Route path="*" element={<Else />} />
  </Route></Routes></MemoryRouter>))
`

// the check-in, where the document is at hand
const CHECK_IN = `
import { createRoot } from "react-dom/client"
import { MemoryRouter } from "react-router-dom"
import { AuthProvider } from "./lib/auth"
import CheckInDialog from "./components/CheckInDialog"
import { initLang } from "./lib/dir"
initLang().then(() => createRoot(document.getElementById("root")!).render(
  <MemoryRouter><AuthProvider><CheckInDialog reservation="RES-1" onClose={() => {}} onDone={() => {}} /></AuthProvider></MemoryRouter>))
`

let bundle
let checkIn
let browser
let context

const bundled = async (contents) => {
  const out = await build({
    stdin: { contents, resolveDir: SRC, loader: "tsx", sourcefile: "entry.tsx" },
    bundle: true, write: false, format: "esm", jsx: "automatic", outdir: "out", logLevel: "silent",
    define: {
      "process.env.NODE_ENV": '"development"',
      "import.meta.env": JSON.stringify({ PROD: false, DEV: true, MODE: "test", BASE_URL: "/" }),
    },
    plugins: [viteGlob],
    loader: { ".png": "dataurl", ".svg": "dataurl", ".jpg": "dataurl", ".woff2": "dataurl", ".mp3": "dataurl" },
  })
  return out.outputFiles.find((f) => f.path.endsWith(".js")).text
}
before(async () => {
  bundle = await bundled(ENTRY)
  checkIn = await bundled(CHECK_IN)
  browser = await chromium.launch()
})
after(() => browser?.close())
afterEach(() => context?.close())

const guest = (reservation, room, name, extra = {}) => ({
  reservation, row: null, guest: `G-${name}`, name, first_names: name.split(" ")[0], last_names: name.split(" ").slice(1).join(" "),
  room, check_in: "2026-12-28", check_out: "2027-01-02", gender: "Female", residence: "AR", residence_proposed: true,
  has_birth: false, missing: [], unknown_countries: [], overdue: false, same_as: null, error_line: null, ready: true, ...extra,
})
const HOUSE = () => [
  guest("R1", "101", "Ana Ferro", { overdue: true }),
  guest("R1", "101", "Bruno Ferro", { row: "o1", guest: null, gender: "", missing: ["sex"], ready: false }),
  guest("R2", "102", "María Fernanda Rodríguez", { missing: ["names"], ready: false, last_names: "Rodríguez", first_names: "María Fernanda" }),
  guest("R3", "103", "Joana Souza", { missing: ["document"], ready: false, residence: "BR" }),
]

/** The page on In House; `server` is the register, to look at or to change from a test. */
async function opened(server = {}, lang = "en") {
  const s = Object.assign(server, {
    people: server.people ?? HOUSE(), registered: [], files: [], changes: server.changes ?? [], nameless: server.nameless ?? [],
    ever: false, calls: [],
  })
  const key = (p) => `${p.reservation}|${p.row ?? ""}`
  const state = () => ({
    people: s.people, nameless: s.nameless, changes: s.changes, need_birth: false, ever_downloaded: s.ever,
    files: s.files.map((f) => ({ ...f, people: f.people.map((p, i) => ({ line: i + 1, reservation: p.reservation, name: p.name, room: p.room })) })),
    registered: s.registered.map((p) => ({ entry: `E-${key(p)}`, reservation: p.reservation, row: p.row, name: p.name, room: p.room,
      check_in: p.check_in, by_hand: p.by_hand, at: "2026-12-28 19:00:00", by: "Rita" })),
  })
  const answers = {
    pending: () => ({ count: s.people.length + s.files.reduce((n, f) => n + f.people.length, 0) }),
    state,
    already_registered: ({ people }) => {
      const who = JSON.parse(people).map(key)
      s.registered.push(...s.people.filter((p) => who.includes(key(p))).map((p) => ({ ...p, by_hand: true })))
      s.people = s.people.filter((p) => !who.includes(key(p)))
      return state()
    },
    back_to_list: ({ entries }) => {
      const who = JSON.parse(entries)
      s.people.push(...s.registered.filter((p) => who.includes(`E-${key(p)}`)))
      s.registered = s.registered.filter((p) => !who.includes(`E-${key(p)}`))
      return state()
    },
    save_person: ({ reservation, row, values, agreed }) => {
      const p = s.people.find((x) => x.reservation === reservation && x.row === (row ?? null))
      const v = JSON.parse(values)
      if (v.document_country && agreed === undefined) return { needs_agreement: 1, difference: 20 }
      if (v.gender) p.missing = p.missing.filter((m) => m !== "sex")
      if (v.first_names) p.missing = p.missing.filter((m) => m !== "names")
      if (v.document) p.missing = p.missing.filter((m) => m !== "document")
      p.ready = !p.missing.length
      return state()
    },
    person: () => ({
      first_names: "Joana", last_names: "Souza", names_ok: true, gender: "Female", birth: "", document: "", document_type: "RG",
      document_country: "", nationality: "Brazilian", residence: "", guest: "G-Joana", locked: ["document_type", "nationality"], documents: [],
    }),
    download: () => {
      const people = s.people.filter((p) => p.ready)
      s.people = s.people.filter((p) => !p.ready)
      s.ever = true
      s.files.push({ name: "F1", at: "2026-12-28 19:05:00", by: "Rita", people })
      return { file: "F1", filename: "ministerio-del-interior-2026-12-28-1905.csv", content: people.map((p) => `1;UY;CI;Núñez;;${p.first_names}`).join("\n") }
    },
    answer: ({ accepted }) => {
      const [f] = s.files.splice(0, 1)
      if (accepted) s.registered.push(...f.people)
      else s.people.push(...f.people.map((p, i) => ({ ...p, error_line: i + 1 })))
      return state()
    },
    nobody_else: () => { s.nameless = []; return state() },
    check_out_changed: () => { s.changes = []; return state() },
  }
  context = await browser.newContext({ locale: "en-GB", timezoneId: "America/Montevideo", acceptDownloads: true, viewport: { width: 1280, height: 900 } })
  await context.addInitScript((l) => {
    localStorage.setItem("kamra-lang", l)
    localStorage.setItem("kamra_property", "Hotel T")
  }, lang)
  const page = await context.newPage()
  page.setDefaultTimeout(5000)
  await page.route(`${ORIGIN}/**`, async (route) => {
    const url = new URL(route.request().url())
    const json = (message) => route.fulfill({ contentType: "application/json", body: JSON.stringify({ message }) })
    if (url.pathname === "/") {
      return route.fulfill({
        contentType: "text/html",
        body: `<!doctype html><html><head><meta name="viewport" content="width=device-width"></head><body><div id="root"></div><script type="module" src="/app.js"></script></body></html>`,
      })
    }
    if (url.pathname === "/app.js") return route.fulfill({ contentType: "text/javascript", body: bundle })
    const body = JSON.parse(route.request().postData() || "{}")
    if (url.pathname.endsWith("property_locale"))
      return json({ currency_symbol: "US$", currency: "USD", locale: "es-UY", guest_register: s.kept ?? true, guest_register_birth: true, id_types: ["National ID", "RG", "Passport"] })
    if (url.pathname.endsWith("front_desk_snapshot"))
      return json({ date: "2026-12-28", today: "2026-12-28", arrivals: [], departures: [], in_house: [], rooms: [] })
    if (url.pathname.endsWith("people_in_house")) return json({ date: "2026-12-28", people: [], adults: 0, children: 0, infants: 0 })
    const method = url.pathname.match(/kamra_uy\.guest_register\.(\w+)$/)?.[1]
    if (method) {
      s.calls.push([method, body])
      if (s.refused) return route.fulfill({ status: 403, contentType: "application/json", body: JSON.stringify({ exc_type: "PermissionError" }) })
      return json(answers[method](body))
    }
    if (url.pathname.includes("Country") || url.search.includes("Country"))
      return route.fulfill({ contentType: "application/json", body: JSON.stringify({ message: [{ name: "Uruguay", code: "uy" }, { name: "Brazil", code: "br" }], data: [{ name: "Uruguay", code: "uy" }, { name: "Brazil", code: "br" }] }) })
    return json(null)
  })
  await page.goto(ORIGIN)
  return page
}
async function register(server, lang) {
  const page = await opened(server, lang)
  await page.locator('a[href="/in-house/register"]').click()
  await page.getByRole("heading", { level: 1 }).waitFor()
  return page
}
const line = (page, name) => page.getByRole("listitem").filter({ hasText: name }).first()

test("In House says how many are left, and leads there; without the permission or the country, no button", async () => {
  let page = await opened()
  await page.getByRole("link", { name: /Download CSV for the Ministry of the Interior\s*4/ }).click()
  await page.getByRole("heading", { name: "Guest register of the Ministry of the Interior" }).waitFor()
  await context.close()
  for (const server of [{ refused: true }, { kept: false }]) {
    page = await opened(server)
    await page.getByRole("tab", { name: /In house/ }).waitFor()
    await page.waitForLoadState("networkidle")
    assert.equal(await page.getByRole("link", { name: /Download CSV/ }).count(), 0)
    await context.close()
  }
})

test("already on the portal: one press, whatever is missing, the line stays where it was, and it is undone", async () => {
  const server = {}
  const page = await register(server)
  const notice = page.getByText(/Before the first download, mark who you already registered by hand/)
  await notice.waitFor()
  const names = async () => (await page.locator("section li").allInnerTexts()).map((x) => x.split("\n")[0])
  const before = await names()
  await line(page, "Joana Souza").getByRole("button", { name: "Already on the portal" }).click()
  await line(page, "Joana Souza").getByText("on the portal").waitFor()
  assert.equal((await names()).length, before.length)
  assert.match((await names())[3], /Joana Souza/)
  await line(page, "Joana Souza").getByRole("button", { name: "Undo" }).click()
  await line(page, "Joana Souza").getByText("Missing: document number").waitFor()
  // the whole room at once, and only it
  await page.getByRole("button", { name: "The whole room is already on the portal" }).click()
  await page.getByText("Already registered (2)").waitFor()
  assert.deepEqual(server.registered.map((p) => p.name), ["Ana Ferro", "Bruno Ferro"])
  assert.equal(await notice.count(), 1)
})

test("the sex and the names, on the line; then the file, and what the portal answered", async () => {
  const server = {}
  const page = await register(server)
  await page.getByRole("button", { name: "Download CSV (1)" }).waitFor()
  await line(page, "Bruno Ferro").getByRole("button", { name: "Male", exact: true }).click()
  await page.getByRole("button", { name: "Download CSV (2)" }).waitFor()
  await line(page, "María Fernanda").getByRole("button", { name: "That is right" }).click()
  assert.deepEqual(JSON.parse(server.calls.filter(([m]) => m === "save_person").at(-1)[1].values), { first_names: "María Fernanda", last_names: "Rodríguez" })
  const [file] = await Promise.all([page.waitForEvent("download"), page.getByRole("button", { name: "Download CSV (3)" }).click()])
  assert.equal(file.suggestedFilename(), "ministerio-del-interior-2026-12-28-1905.csv")
  const bytes = await readFile(await file.path())
  assert.equal(bytes.toString("utf8"), ["Ana", "Bruno", "María Fernanda"].map((n) => `1;UY;CI;Núñez;;${n}`).join("\n"))
  assert.notEqual(bytes[0], 0xef)
  await page.getByRole("heading", { name: "File of 3 people: what did the portal say?" }).waitFor()
  assert.equal(await page.getByText(/Before the first download/).count(), 0)
  assert.match(await page.getByRole("listitem").filter({ hasText: "Line 2" }).innerText(), /Bruno Ferro/)
  await page.getByRole("button", { name: "It gave an error" }).click()
  await line(page, "Bruno Ferro").getByText("Line 2 of the file with the error").waitFor()
  await page.getByText(/press "Already on the portal" on that person/).waitFor()
  await Promise.all([page.waitForEvent("download"), page.getByRole("button", { name: "Download CSV (3)" }).click()])
  await page.getByRole("button", { name: "The portal accepted it" }).click()
  await page.getByText("Already registered (3)").waitFor()
})

test("without the date of birth the button says Complete, ready or not; with everything, See or correct", async () => {
  const page = await register({ people: [guest("R1", "101", "Ana Ferro"), guest("R2", "102", "Luis Paz", { has_birth: true })] })
  await line(page, "Ana Ferro").getByRole("button", { name: "Complete" }).waitFor()
  await line(page, "Luis Paz").getByRole("button", { name: "See or correct" }).waitFor()
})

test("completing: the main guest's document is read, and a change in the tax is said before it is saved", async () => {
  const server = {}
  const page = await register(server)
  await line(page, "Joana Souza").getByRole("button", { name: "Complete" }).click()
  const form = page.getByRole("form", { name: "Details of Joana Souza" })
  await form.getByText("RG").waitFor()
  assert.equal(await form.getByLabel("Type of document").count(), 0)
  assert.equal(await form.getByRole("link", { name: "Correct it on the guest's profile" }).getAttribute("href"), "/guests/G-Joana")
  await form.getByLabel("Document number").fill("12345678")
  await form.getByLabel("Country of the document").fill("Uruguay")
  await form.getByRole("button", { name: "Save", exact: true }).click()
  await form.getByText(/pays US\$\s?20.00 more in tax/).waitFor()
  assert.equal(server.people.find((p) => p.name === "Joana Souza").ready, false)
  await form.getByRole("button", { name: "Yes, save it" }).click()
  await page.getByRole("button", { name: "Download CSV (2)" }).waitFor()
  assert.equal(server.calls.filter(([m]) => m === "save_person").at(-1)[1].agreed, 20)
})

test("without the date of birth the list says who, and where to put it", async () => {
  const page = await register({ people: [guest("R1", "101", "Ana Ferro", { missing: ["birth"], ready: false }), guest("R2", "102", "Luis Paz", { has_birth: true })] })
  await line(page, "Ana Ferro").getByText('Missing: date of birth. Put the date in "Complete".').waitFor()
  assert.equal(await line(page, "Luis Paz").getByText(/Missing/).count(), 0)
  await line(page, "Ana Ferro").getByRole("button", { name: "Complete" }).click()
  const form = page.getByRole("form", { name: "Details of Ana Ferro" })
  await form.getByText("Needed for the Ministry of the Interior.").waitFor()
  await form.getByLabel("Date of birth").fill("1985-09-25")
  await form.getByText("Needed for the Ministry of the Interior.").waitFor({ state: "detached" })
})

test("a check-out that changed, and somebody nobody wrote down", async () => {
  const page = await register({
    people: [], changes: [{ entry: "E1", reservation: "R1", name: "Ana Ferro", room: "101", was: "2026-12-30", now: "2027-01-02" }],
    nameless: [{ reservation: "R9", room: "109", guest_name: "Luis Paz", count: 1, check_in: "2026-12-28", overdue: false }],
  })
  await page.getByText(/Ana Ferro, room 101: from 30\/12 to 02\/01/).waitFor()
  await page.getByRole("button", { name: "Changed on the portal" }).click()
  await page.getByText(/Change the check-out/).waitFor({ state: "detached" })
  await page.getByText(/1 person still has to be written down/).waitFor()
  await page.getByRole("button", { name: "Nobody else came" }).click()
  await page.getByText("Nobody is left to register.").waitFor()
})

function flow(guest = {}) {
  return {
    reservation: {
      name: "RES-1", status: "Confirmed", guest: "G-1", guest_name: "Ana Ferro", room_type: "RT-1",
      check_in_date: "2026-12-20", check_out_date: "2026-12-22", nights: 2, adults: 2, children: 0, vip: 0,
      source: "Direct", special_requests: "", checked_in_by: null, checked_in_at: null,
    },
    guest: {
      name: "G-1", full_name: "Ana Ferro", phone: null, email: "guest@example.com", nationality: null,
      id_type: null, id_number: null, id_on_file: true, id_expiry_date: null, id_status: "none", id_used_count: 0,
      has_photo: false, gender: null, date_of_birth: null, address: "", home_nationality: ["Uruguayan", "Uruguay"], ...guest,
    },
    vocabulary: { id_types: ["National ID", "Passport"], visa_section: "", visa_hint: "" },
    steps: [{ step_key: "guest_ids", step_type: "confirm", title: "Guest & IDs", instruction: "", prompt_to_guest: "", is_blocking: 0,
      relevant: true, state: "pending", tip: "", role: null }],
    residence: null,
    invoice_currency: null,
    missing_required: [],
    pending_backfill: [],
    rooms: [],
    request_presets: [],
    till: null,
    ids: { ok: true, missing: [], online: false, precheckin_status: "", precheckin_on: null, occupants: [
      { row: "o1", full_name: "Nina Ferro", age: null, gender: "Female", nationality: "Uruguayan", has_id: false, exempt: false }] },
    billing: {
      payer: "Guest", source: "Direct", channel: null, ota_ref: null, pay_at_hotel: 0, company: null,
      company_name: null, billing_rules: [], group_booking: null, group_name: null, stay_total: 200,
      advance_paid: 0, balance_due: 200, options: ["Guest"],
    },
    room: {
      room: "R-101", room_number: "101", housekeeping_status: "Clean", entire_place: null,
      room_type_name: "Doble", assigned_by: null, assigned_at: null,
    },
    deposit: { applies: false, satisfied: true, security: null, advance: null, security_due: 0, advance_due: 0 },
    grc: { signed: false },
    keys: { count: 1, cards: "", issued_by: null, adapter: "", adapter_label: "", manual: true },
    stay_info: {
      guest_wifi_name: "", guest_wifi_password: "", breakfast_hours: "", emergency_number: "",
      guest_info_note: "", checkout_time: "", configured: false,
    },
    room_charges: { allowed: true, recommend_block: false },
    records: {},
  }
}

/** The check-in open on the guests' step; `saved` gets what each save sent. */
async function checkingIn(kept, guest) {
  context = await browser.newContext({ locale: "en-GB", timezoneId: "America/Montevideo", viewport: { width: 1280, height: 900 } })
  await context.addInitScript(() => {
    localStorage.setItem("kamra-lang", "en")
    localStorage.setItem("kamra_property", "Hotel T")
  })
  const page = await context.newPage()
  page.setDefaultTimeout(5000)
  await page.clock.setFixedTime(new Date("2026-12-28T15:00:00Z"))
  const saved = []
  await page.route(`${ORIGIN}/**`, async (route) => {
    const { pathname } = new URL(route.request().url())
    const json = (message) => route.fulfill({ contentType: "application/json", body: JSON.stringify({ message }) })
    if (pathname === "/") return route.fulfill({ contentType: "text/html", body: '<!doctype html><body><div id="root"></div><script type="module" src="/app.js"></script></body>' })
    if (pathname === "/app.js") return route.fulfill({ contentType: "text/javascript", body: checkIn })
    if (pathname.endsWith("property_locale"))
      return json({ currency_symbol: "US$", currency: "USD", locale: "es-UY", default_nationality: "Uruguayan", adult_age: 18, ...(kept ? { guest_register: true, guest_register_birth: true, minor_ids: "optional" } : {}) })
    if (/save_guest_details|update_occupants/.test(pathname)) saved.push(JSON.parse(route.request().postData()))
    if (pathname.endsWith("update_occupants")) return json({ rows: [{ row: "o2" }] })
    if (/checkin_flow|save_guest_details/.test(pathname)) return json(flow(guest))
    return json(null)
  })
  await page.goto(ORIGIN)
  await page.getByPlaceholder("Full name").waitFor()
  return { page, saved }
}

const sexOf = (page) => page.locator("label", { hasText: /^Sex/ }).locator("select")

test("the check-in takes the sex and the dates of birth; a child's gives the age, and their document is not waited for", async () => {
  const { page, saved } = await checkingIn(true)
  const needed = page.getByText("Needed for the Ministry of the Interior.")
  assert.equal(await needed.count(), 2)
  await page.getByLabel("Date of birth").nth(1).fill("2019-03-04")
  assert.equal(await needed.count(), 1)
  assert.equal(await page.getByPlaceholder("Age").inputValue(), "7")
  await page.getByText("Child: the check-in does not wait for the ID.").waitFor()
  await page.getByPlaceholder("ID number").fill("5.111.222-3")
  await page.getByRole("button", { name: "Save guests" }).click()
  await page.getByText("Not saved yet").waitFor({ state: "detached" })
  const [nina] = saved[0].occupants
  assert.deepEqual([nina.date_of_birth, nina.age, nina.id_number], ["2019-03-04", 7, "5.111.222-3"])
  await sexOf(page).selectOption("Female")
  await page.getByLabel("Date of birth").first().fill("1985-09-25")
  await page.getByRole("button", { name: "Done, continue" }).click()
  for (let i = 0; i < 50 && saved.length < 2; i++) await page.waitForTimeout(50)
  assert.deepEqual([saved[1].gender, saved[1].date_of_birth], ["Female", "1985-09-25"])
})

test("another ID number empties the sex and the birth nobody wrote; the number of before brings them back", async () => {
  const { page, saved } = await checkingIn(true, { id_type: "National ID", id_number: "••••1099", gender: "Male", date_of_birth: "1971-07-07" })
  const number = page.getByLabel("New ID number (leave empty to keep)")
  const birth = page.getByLabel("Date of birth").first()
  const shown = async () => [await sexOf(page).inputValue(), await birth.inputValue()]
  const sent = async (n) => {
    await page.getByRole("button", { name: "Done, continue" }).click()
    for (let i = 0; i < 50 && saved.length < n; i++) await page.waitForTimeout(50)
    return [saved[n - 1].id_number, saved[n - 1].gender, saved[n - 1].date_of_birth]
  }
  assert.deepEqual(await shown(), ["Male", "1971-07-07"])
  await number.fill("22222222")
  assert.deepEqual(await shown(), ["", ""])
  await number.fill("3.011.109-9")
  assert.deepEqual(await shown(), ["Male", "1971-07-07"])
  await number.fill("22222222")
  await number.fill("")
  assert.deepEqual(await shown(), ["Male", "1971-07-07"])
  // what the desk wrote stays, and is sent even when it is what the first person had
  await number.fill("22222222")
  await sexOf(page).selectOption("Male")
  assert.deepEqual(await shown(), ["Male", ""])
  await number.fill("22222223")
  assert.deepEqual(await shown(), ["Male", ""])
  assert.deepEqual(await sent(1), ["22222223", "Male", undefined])
})

test("another ID number with nothing else written sends neither the sex nor the birth", async () => {
  const { page, saved } = await checkingIn(true, { id_type: "National ID", id_number: "••••1099", gender: "Male", date_of_birth: "1971-07-07" })
  await page.getByLabel("New ID number (leave empty to keep)").fill("22222222")
  await page.getByRole("button", { name: "Done, continue" }).click()
  for (let i = 0; i < 50 && !saved.length; i++) await page.waitForTimeout(50)
  assert.deepEqual([saved[0].id_number, saved[0].gender, saved[0].date_of_birth], ["22222222", undefined, undefined])
})

test("one character corrected keeps the sex and the birth, unless another stay is on the profile", async () => {
  const guest = { id_type: "National ID", id_number: "••••1099", gender: "Male", date_of_birth: "1971-07-07" }
  // corrected, dropped, added, swapped, corrected before what is seen; then two characters, and another number
  const typed = ["30111098", "3011109", "301110999", "30110199", "30211099", "30111088", "22222222"]
  for (const [shared, kept] of [[false, [1, 1, 1, 1, 1, 0, 0]], [true, [0, 0, 0, 0, 1, 0, 0]]]) {
    const { page } = await checkingIn(true, { ...guest, shared })
    const shown = []
    for (const number of typed) {
      await page.getByLabel("New ID number (leave empty to keep)").fill(number)
      const now = [await sexOf(page).inputValue(), await page.getByLabel("Date of birth").first().inputValue()]
      assert.ok(["Male,1971-07-07", ","].includes(String(now)))
      shown.push(now[0] ? 1 : 0)
    }
    assert.deepEqual(shown, kept)
  }
})

test("where the country keeps no such register, the check-in asks for what it always did", async () => {
  const { page } = await checkingIn(false)
  assert.equal(await page.getByLabel("Date of birth").count(), 0)
  assert.equal(await sexOf(page).count(), 0)
})
