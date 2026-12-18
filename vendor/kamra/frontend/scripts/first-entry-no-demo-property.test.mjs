// The first entry to the panel from a new browser asks nothing of
// DEMO_PROPERTY: until my_properties answers, a browser that never chose a
// property only knows the demo one, which a real site does not have. The
// screens (Today's snapshot and dashboard, kept in the offline cache too) and
// the cashier's PIN status wait for the site's property. With a property
// already saved, everything is asked at once, as before; on the demo site the
// demo property is still the one asked. The real App, with its providers, runs
// in headless Chromium against a stubbed server:
//
//   node --test scripts/first-entry-no-demo-property.test.mjs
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
import { MemoryRouter } from "react-router-dom"
import { AuthProvider } from "./lib/auth"
import { CashierAuthProvider } from "./lib/cashierAuth"
import App from "./App"
import { initLang } from "./lib/dir"

initLang().then(() => createRoot(document.getElementById("root")!).render(
  <MemoryRouter initialEntries={["/"]}>
    <AuthProvider>
      <CashierAuthProvider>
        <App />
      </CashierAuthProvider>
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

/** A site with these properties; every ask is kept with the property it names. */
class Server {
  constructor(properties, { listDelay = 0 } = {}) {
    this.properties = properties
    this.listDelay = listDelay // ms my_properties takes to answer
    this.listed = false // my_properties has answered
    this.asks = [] // { method, property } in order, property null when the ask names none
  }

  /** the properties `method` was asked for, in order */
  asked(method) {
    return this.asks.filter((a) => a.method === method).map((a) => a.property)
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
    if (!url.pathname.startsWith("/api/method/")) return route.abort()
    const method = url.pathname.replace("/api/method/", "")
    let params = {}
    try {
      params = JSON.parse(route.request().postData() || "{}")
    } catch {
      /* a GET */
    }
    this.asks.push({ method, property: params.property ?? null })
    const reply = (message) => route.fulfill({ contentType: "application/json", body: JSON.stringify({ message }) })
    switch (method) {
      case "kamra.api.whoami":
        return reply({ user: "desk@example.com", full_name: "Desk", roles: ["Front Desk"] })
      case "kamra.api.my_properties":
        await new Promise((r) => setTimeout(r, this.listDelay))
        this.listed = true
        return reply(this.properties.map((name) => ({ name, property_name: name, city: null })))
      case "kamra.public_api.site_info":
        return reply({ demo_mode: false, source_code: [] })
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
    document.cookie = "user_id=desk%40example.com; path=/"
  }, saved)
  const page = await context.newPage()
  pages.push(page)
  page.setDefaultTimeout(5000)
  await page.route(`${ORIGIN}/**`, (route) => server.answer(route))
  await page.goto(`${ORIGIN}/`)
  return page
}

/** Waits until `method` has been asked for `property`, then a little more for anything late. */
async function askedFor(server, method, property) {
  const until = Date.now() + 8000
  while (!server.asked(method).includes(property)) {
    if (Date.now() > until) assert.fail(`${method} never asked for ${property}: ${JSON.stringify(server.asks)}`)
    await new Promise((r) => setTimeout(r, 20))
  }
  await new Promise((r) => setTimeout(r, 300))
}

/** The offline copies this browser keeps that name `property`. */
const cachedFor = (page, property) =>
  page.evaluate((p) => Object.keys(localStorage).filter((k) => k.startsWith("kamra.offline.v1:read:") && k.includes(p)), property)

const DEMO_ASKS = (server) => server.asks.filter((a) => a.property === DEMO).map((a) => a.method)

describe("The first entry to the panel", () => {
  test("a new browser asks nothing of the demo property: not the network, not the offline copy", async () => {
    const server = new Server(["Hotel T"])
    const page = await opened(server)
    await askedFor(server, "kamra.api.front_desk_snapshot", "Hotel T")
    await askedFor(server, "kamra.dashboards.property_dashboard", "Hotel T")
    await askedFor(server, "kamra.api.cashier_pin_status", "Hotel T")
    assert.deepEqual(DEMO_ASKS(server), [], "nothing asked of the demo property")
    assert.deepEqual(await cachedFor(page, DEMO), [], "no offline copy of the demo property")
    assert.equal((await cachedFor(page, "Hotel T")).length > 0, true, "Today's copy is kept for the site's property")
    assert.equal(await page.evaluate(() => localStorage.getItem("kamra_property")), "Hotel T")
  })

  test("with a property saved, Today asks for it at once, as before", async () => {
    // my_properties slow: a browser that knows its property does not wait for it
    const server = new Server(["Hotel T"], { listDelay: 2000 })
    await opened(server, { saved: "Hotel T" })
    await askedFor(server, "kamra.api.front_desk_snapshot", "Hotel T")
    await askedFor(server, "kamra.api.cashier_pin_status", "Hotel T")
    assert.equal(server.listed, false, "asked before my_properties answered")
    assert.deepEqual(DEMO_ASKS(server), [])
    assert.deepEqual(server.asked("kamra.api.cashier_pin_status"), ["Hotel T"], "the PIN status, once")
  })

  test("a new browser on the demo site still works on the demo property", async () => {
    const server = new Server([DEMO])
    await opened(server)
    await askedFor(server, "kamra.api.front_desk_snapshot", DEMO)
    await askedFor(server, "kamra.api.cashier_pin_status", DEMO)
    assert.deepEqual([...new Set(server.asked("kamra.api.front_desk_snapshot"))], [DEMO])
    assert.deepEqual(server.asked("kamra.api.cashier_pin_status"), [DEMO], "the PIN status, once")
  })
})
