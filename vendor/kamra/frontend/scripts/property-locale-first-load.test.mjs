// The property's country pack (kamra.api.property_locale) is asked for the
// property this browser works on - never for DEMO_PROPERTY just because a new
// browser has not chosen one yet. A real site has no demo property, so that
// first ask was a 404 on every new browser. With a property already saved the
// shell asks at once, as before. The real AppShell runs in headless Chromium
// against a stubbed server:
//
//   node --test scripts/property-locale-first-load.test.mjs
//
// Needs this frontend's node_modules (esbuild comes with vite, playwright is
// a dev dependency) and playwright's Chromium. No network.

import assert from "node:assert/strict"
import path from "node:path"
import { after, before, beforeEach, describe, test } from "node:test"
import { build } from "esbuild"
import { viteGlob } from "./esbuild-vite-glob.mjs"
import { chromium } from "playwright"

const SRC = path.resolve(import.meta.dirname, "../src")
const ORIGIN = "http://kamra.test"
const DEMO = "Kamra Demo Palace"

const ENTRY = `
import { createRoot } from "react-dom/client"
import { MemoryRouter, Route, Routes } from "react-router-dom"
import { AuthProvider } from "./lib/auth"
import AppShell from "./AppShell"
import { initLang } from "./lib/dir"

initLang().then(() => createRoot(document.getElementById("root")!).render(
  <MemoryRouter initialEntries={["/"]}>
    <AuthProvider>
      <Routes>
        <Route element={<AppShell />}>
          <Route path="/" element={<p>Today</p>} />
        </Route>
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
    loader: { ".png": "dataurl", ".svg": "dataurl", ".jpg": "dataurl", ".woff2": "dataurl", ".mp3": "dataurl" },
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

const LOCALE = {
  currency_symbol: "$", locale: "es-UY", currency: "UYU", tax_label: "IVA", tax_id_label: "RUT",
  tax_rates: [0, 10, 22], id_types: [], id_type_hints: {}, payment_modes: ["Cash"],
  instant_payment_modes: [], outlet_payment_modes: ["Cash"], default_nationality: "", adult_age: 18,
  minor_ids: "foreign", fnb_charge_words: [],
  integrations: { payment_gateways: [], tax_return: false, verify_tax_id: false, verify_guest_id: false },
}

/** A site with these properties: the pack of any other one is a 404, as on Frappe. */
class Server {
  constructor(properties) {
    this.properties = properties
    this.locales = [] // the property of each property_locale ask, in order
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
      case "kamra.api.property_locale": {
        const { property } = JSON.parse(route.request().postData() || "{}")
        this.locales.push(property)
        if (!this.properties.includes(property)) {
          return route.fulfill({
            status: 404, contentType: "application/json",
            body: JSON.stringify({ exc_type: "DoesNotExistError", _server_messages: "[]" }),
          })
        }
        return reply(LOCALE)
      }
      case "kamra.public_api.site_info":
        return reply({ demo_mode: false, source_code: [] })
      case "kamra.api.my_properties":
        return reply(this.properties.map((name) => ({ name, property_name: name, city: null })))
      case "kamra.api.enabled_modules":
      case "kamra.apps.my_apps":
        return reply([])
      case "kamra.notifications.bell":
        return reply({ modules: [], unread: 0, items: [] })
      default:
        return reply(null)
    }
  }
}

let pages = []
beforeEach(async () => {
  await Promise.all(pages.map((p) => p.context().close()))
  pages = []
})

/** Opens the panel; `saved` is the property this browser chose before (none: a new browser). */
async function opened(server, { saved = null } = {}) {
  const context = await browser.newContext({ viewport: { width: 1280, height: 900 } })
  await context.addInitScript((p) => {
    localStorage.setItem("kamra-lang", "en")
    if (p) localStorage.setItem("kamra_property", p)
    sessionStorage.setItem("kamra:app", "front-desk")
  }, saved)
  const page = await context.newPage()
  pages.push(page)
  page.setDefaultTimeout(5000)
  page.failed = []
  page.on("response", (r) => {
    if (r.status() >= 400) page.failed.push(`${r.status()} ${new URL(r.url()).pathname}`)
  })
  await page.route(`${ORIGIN}/**`, (route) => server.answer(route))
  await page.goto(`${ORIGIN}/`)
  return page
}

/** Waits until the pack of `property` has been asked; everything asked before it is in server.locales. */
async function packAsked(server, property) {
  const until = Date.now() + 5000
  while (!server.locales.includes(property)) {
    if (Date.now() > until) assert.fail(`property_locale never asked for ${property}: ${JSON.stringify(server.locales)}`)
    await new Promise((r) => setTimeout(r, 20))
  }
}

describe("The property's pack on entering the panel", () => {
  test("a new browser asks only for the site's property: no 404", async () => {
    const server = new Server(["Hotel T"])
    const page = await opened(server)
    await packAsked(server, "Hotel T")
    assert.deepEqual(server.locales, ["Hotel T"], "nothing asked of the demo property first")
    assert.deepEqual(page.failed, [])
    await page.waitForFunction(() => JSON.parse(localStorage.getItem("kamra_locale") || "{}").locale === "es-UY")
    assert.equal(await page.evaluate(() => localStorage.getItem("kamra_property")), "Hotel T")
  })

  test("with a property saved, its pack is asked at once, as before", async () => {
    const server = new Server(["Hotel T"])
    const page = await opened(server, { saved: "Hotel T" })
    await packAsked(server, "Hotel T")
    assert.equal(server.locales[0], "Hotel T")
    assert.equal(server.locales.includes(DEMO), false)
    assert.deepEqual(page.failed, [])
    await page.waitForFunction(() => JSON.parse(localStorage.getItem("kamra_locale") || "{}").locale === "es-UY")
  })

  test("a new browser on the demo site still gets the demo property's pack", async () => {
    const server = new Server([DEMO])
    const page = await opened(server)
    await packAsked(server, DEMO)
    assert.deepEqual(server.locales, [DEMO])
    assert.deepEqual(page.failed, [])
    await page.waitForFunction(() => JSON.parse(localStorage.getItem("kamra_locale") || "{}").locale === "es-UY")
  })
})
