// Signing in with two-factor on: the password is right, Frappe answers 200 with
// `verification` and `tmp_id` and opens no session, and the screen asks for the
// code. Every refusal says what happened: wrong code, the time ran out, the
// account is locked. Without two-factor the screen is the one of always. The
// real Login runs in headless Chromium against a stubbed server that answers
// what frappe.auth and frappe.twofactor answer:
//
//   node --test scripts/login-second-step.test.mjs
//
// Needs this frontend's node_modules (esbuild comes with vite, playwright is
// a dev dependency) and playwright's Chromium. No network: every request the
// page makes is answered here.

import assert from "node:assert/strict"
import path from "node:path"
import { after, before, test } from "node:test"
import { build } from "esbuild"
import { viteGlob } from "./esbuild-vite-glob.mjs"
import { chromium } from "playwright"

const SRC = path.resolve(import.meta.dirname, "../src")
const ORIGIN = "http://kamra.test"

const ENTRY = `
import { createRoot } from "react-dom/client"
import Login from "./screens/Login"
import { initLang } from "./lib/dir"

initLang().then(() => createRoot(document.getElementById("root")!).render(
  <Login onSuccess={() => { document.title = "in" }} />,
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
  bundle = out.outputFiles.find((f) => f.path.endsWith(".js")).text
  browser = await chromium.launch()
})

after(async () => {
  await browser?.close()
})

const IN = [200, { message: "Logged In", home_page: "/desk", full_name: "Manager" }]
const ASKS = [200, { verification: { method: "OTP App", setup: true }, tmp_id: "ab12cd34" }]
const refused = (message) => [401, { message, exc_type: "AuthenticationError" }]
const LOCKED = [500, {
  exc_type: "SecurityException",
  _server_messages: JSON.stringify([JSON.stringify({ message: "Your account has been locked and will resume after 300 seconds" })]),
}]

/** The sign-in screen; `answers`, what the server says to each sign-in, in order. */
async function open(answers, lang = "en") {
  const sent = []
  const context = await browser.newContext()
  await context.addInitScript((code) => localStorage.setItem("kamra-lang", code), lang)
  const page = await context.newPage()
  page.setDefaultTimeout(5000)
  await page.clock.install()
  await page.route(`${ORIGIN}/**`, (route) => {
    const url = new URL(route.request().url())
    if (url.pathname === "/") {
      return route.fulfill({
        contentType: "text/html",
        body: `<!doctype html><html><head><title>out</title></head><body><div id="root"></div><script type="module" src="/app.js"></script></body></html>`,
      })
    }
    if (url.pathname === "/app.js") return route.fulfill({ contentType: "text/javascript", body: bundle })
    if (url.pathname === "/api/method/login") {
      sent.push(route.request().postDataJSON())
      const [status, body] = answers[sent.length - 1]
      return route.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) })
    }
    if (url.pathname.endsWith(".enabled_ui_languages"))
      return route.fulfill({ contentType: "application/json", body: JSON.stringify({ message: { languages: ["en", "es", "pt"] } }) })
    return route.fulfill({ contentType: "application/json", body: JSON.stringify({ message: {} }) })
  })
  await page.goto(`${ORIGIN}/`)
  const pwd = page.locator("input[type=password]")
  const code = page.locator("input[autocomplete=one-time-code]")
  const submit = page.locator("button[type=submit]")
  await pwd.waitFor()
  return {
    page, sent, pwd, code, submit,
    password: async () => {
      await page.locator("input[autocomplete=username]").fill("manager@example.com")
      await pwd.fill("right-password")
      await submit.click()
    },
    says: (text) => page.getByText(text, { exact: true }).waitFor(),
    entered: () => page.waitForFunction(() => document.title === "in"),
    close: () => context.close(),
  }
}

test("with two-factor, the password leads to the code and the code opens the session", async () => {
  const s = await open([ASKS, IN])
  await s.password()
  await s.says("Enter the 6-digit code from your authenticator app.")
  assert.equal(await s.page.title(), "out", "a 200 without a session is not a sign-in")
  assert.equal(await s.submit.isDisabled(), true)
  await s.code.fill("123 456")
  await s.submit.click()
  await s.entered()
  assert.deepEqual(s.sent, [{ usr: "manager@example.com", pwd: "right-password" }, { tmp_id: "ab12cd34", otp: "123456" }])
  await s.close()
})

test("a wrong code says so and lets you try again; one that ran out goes back to the password", async () => {
  // the words of Frappe come translated: the screen does not read them
  const s = await open([ASKS, refused("Código de Verificación incorrecto"), refused("Detalles de inicio de sesión incompletos")], "es")
  await s.password()
  await s.code.fill("000000")
  await s.submit.click()
  await s.says("Ese código no es correcto. Escribe el que enseña ahora tu aplicación.")
  assert.equal(await s.code.inputValue(), "")
  await s.page.clock.fastForward(181_000)
  await s.code.fill("123456")
  await s.submit.click()
  await s.says("Se acabó el tiempo para escribir el código. Vuelve a entrar.")
  assert.equal(await s.pwd.count(), 1)
  assert.equal(await s.page.title(), "out")
  await s.close()
})

test("a locked account says how long to wait, at the password and at the code", async () => {
  const s = await open([LOCKED, ASKS, LOCKED])
  await s.password()
  await s.says("Too many failed attempts. Wait 5 min and try again.")
  await s.password()
  await s.code.fill("123456")
  await s.submit.click()
  await s.says("Too many failed attempts. Wait 5 min and try again.")
  assert.equal(await s.pwd.count(), 1)
  await s.close()
})

test("without two-factor nothing changes: in with the password, or it is wrong", async () => {
  const s = await open([refused("Invalid login credentials"), IN])
  await s.password()
  await s.says("Wrong email, username, or password.")
  await s.password()
  await s.entered()
  assert.equal(await s.code.count(), 0)
  await s.close()
})
