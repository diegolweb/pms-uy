// The hotel's amounts in its second currency (src/lib/secondCurrency.ts): the booking
// window's «Show in» and the top bar's converter. A desk reads these figures to a guest,
// so the sum is checked both ways, to the cent. No browser:
//
//   node --test scripts/second-currency.test.mjs

import assert from "node:assert/strict"
import fs from "node:fs"
import os from "node:os"
import path from "node:path"
import { test } from "node:test"
import { pathToFileURL } from "node:url"
import { build } from "esbuild"

const lib = path.resolve(import.meta.dirname, "../src/lib")
const stubs = {
  react: `export const useEffect = () => {}; export const useState = (v) => [v, () => {}]`,
  api: `export const call = async () => null; export const getCurrentProperty = () => ""`,
  dir: `export const adoptGuestLanguage = () => {}; export const applyEnabledLanguages = () => {}`,
  i18n: `export const t = (s) => s`,
}
const dir = fs.mkdtempSync(path.join(os.tmpdir(), "second-currency-"))
await build({
  entryPoints: { money: `${lib}/money.ts`, second: `${lib}/secondCurrency.ts` },
  bundle: true, splitting: true, format: "esm", platform: "node", outdir: dir, logLevel: "silent",
  plugins: [{
    name: "stand-ins",
    setup(b) {
      b.onResolve({ filter: /^(react|\.\/api|\.\/dir|\.\/i18n)$/ }, (a) => ({ path: a.path.replace("./", ""), namespace: "stub" }))
      b.onLoad({ filter: /.*/, namespace: "stub" }, (a) => ({ contents: stubs[a.path], loader: "js" }))
    },
  }],
})
Object.defineProperty(globalThis, "localStorage", { value: undefined, configurable: true })
const { adoptUiLocale, fmtMoney } = await import(pathToFileURL(path.join(dir, "money.js")).href)
const { convert, currencyNames, hasRate, moneyIn, quoted, rateText } =
  await import(pathToFileURL(path.join(dir, "second.js")).href)

// books in dollars, a peso kept as dollars with 9 places: 40.123 pesos a dollar
const peso = { currency: "UYU", symbol: "$", home_currency: "USD", rate: 0.024923361, rate_date: "2026-12-17" }
const dollars = () => adoptUiLocale({ currency: "USD", locale: "es-UY", currency_symbol: "US$" })

test("dollars to pesos and back, at the rate as it was quoted", () => {
  dollars()
  assert.deepEqual(quoted(peso.rate), { perHome: true, n: 40.123 })
  assert.equal(rateText(peso), "US$1 = $40,123")
  assert.equal(convert(100, peso, "second"), 4012.3)
  assert.equal(convert(4012.3, peso, "home"), 100)
  // a large figure adds no cents of its own (through the 9 places it would be 8 cents more)
  assert.equal(convert(100000, peso, "second"), 4012300)
  for (const n of [38.5, 40, 39.97, 40.1234, 43.005])
    assert.equal(quoted(Number((1 / n).toFixed(9))).n, n)
})

test("half a cent rounds up, the same for money owed back", () => {
  dollars()
  const forty = { ...peso, rate: 0.025 }
  assert.equal(convert(0.2, forty, "home"), 0.01) // 0.005
  assert.equal(convert(0.19, forty, "home"), 0)
  assert.equal(convert(1.005, { ...peso, rate: 1 }, "home"), 1.01)
  assert.equal(convert(-0.2, forty, "home"), -0.01)
})

test("a hotel whose own money is the small one: the rate the other way round", () => {
  adoptUiLocale({ currency: "INR", locale: "en-IN", currency_symbol: "₹" })
  const usd = { currency: "USD", symbol: "$", home_currency: "INR", rate: 83.105, rate_date: "2026-12-17" }
  assert.equal(rateText(usd), "$1 = ₹83.105")
  assert.equal(convert(100, usd, "home"), 8310.5)
  assert.equal(convert(8310.5, usd, "second"), 100)
  assert.equal(moneyIn(usd)(8310.5), "$100.00")
})

test("what the window writes: the hotel's own money as always, or pesos", () => {
  dollars()
  for (const n of [0, 1210, 1210.5, -45.1, 0.005]) assert.equal(moneyIn(null)(n), fmtMoney(n))
  assert.equal(moneyIn(peso)(1210), "$48.548,83")
  assert.equal(moneyIn(peso)(-10), "-$401,23")
  assert.deepEqual(currencyNames(peso), { home: "Dollars", second: "Pesos" })
})

test("no rate for today: nothing to convert with", () => {
  assert.equal(hasRate({ ...peso, rate: null, rate_date: null }), false)
  assert.equal(hasRate(null), false)
  assert.equal(hasRate(peso), true)
})
