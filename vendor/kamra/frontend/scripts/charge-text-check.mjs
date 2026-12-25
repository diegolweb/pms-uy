#!/usr/bin/env node
/** Checks for what a line of the bill says (lib/chargeText.ts, HR lote 67, L67-p-3): the cleaning fee and the pet
 *  charge Kamra writes in English on the line read, with their type, in the reader's language, with the real es and
 *  pt translations. Pure Node: the real code is bundled, the translations are read from src/i18n/locales. */
import assert from "node:assert/strict"
import fs from "node:fs"
import os from "node:os"
import path from "node:path"
import { fileURLToPath, pathToFileURL } from "node:url"
import { build } from "esbuild"

const src = fileURLToPath(new URL("../src/", import.meta.url))
const dir = fs.mkdtempSync(path.join(os.tmpdir(), "charge-text-check-"))
await build({
  entryPoints: { chargeText: src + "lib/chargeText.ts" },
  bundle: true, format: "esm", platform: "node", outdir: dir, logLevel: "silent",
})
const { chargeText, WRITTEN } = await import(pathToFileURL(path.join(dir, "chargeText.js")).href)
fs.rmSync(dir, { recursive: true, force: true })

const words = (lang) => JSON.parse(fs.readFileSync(path.join(src, "i18n/locales", lang + ".json"), "utf8"))
const say = (lang) => {
  const w = lang === "en" ? {} : words(lang)
  return (s, vars) => (w[s] || s).replace(/\{(\w+)\}/g, (all, k) => (vars && vars[k] != null ? String(vars[k]) : all))
}
// a night and an amount as a screen in that language writes them
const format = (lang) => ({
  date: (iso) => (lang === "en" ? iso : iso.split("-").reverse().slice(0, 2).join("/")),
  money: (n) => "US$" + (lang === "en" ? n.toFixed(2) : n.toFixed(2).replace(".", ",")),
})
// a line as the bill and the check-out sheet write it: its type, then what is written on it
const line = (lang, type, description) => {
  const t = say(lang)
  const text = chargeText(type, description, t, format(lang))
  return text ? `${t(type)}: ${text}` : t(type)
}

assert.equal(line("es", "Cleaning Fee", "Cleaning fee"), "Cargo de limpieza")
assert.equal(line("pt", "Cleaning Fee", "Cleaning fee"), "Taxa de limpeza")
assert.equal(line("en", "Cleaning Fee", "Cleaning fee"), "Cleaning Fee", "said once, not twice")
assert.equal(line("es", "Pet Charge", "Pets × 1"), "Cargo por mascota: Mascotas × 1")
assert.equal(line("pt", "Pet Charge", "Pets × 2"), "Taxa para animais de estimação: Animais de estimação × 2")
assert.equal(line("en", "Pet Charge", "Pets × 1"), "Pet Charge: Pets × 1")
// every other line Kamra writes by itself (68I), and the type of the rate correction («Rate Adjustment»): the extra guest, the rate correction, the voucher, the meal plan,
// day use, a line voided, moved or split, a credit note and the advance kept at a no-show
const lines = {
  "Extra Guests|1 extra guests by arrangement": ["Huéspedes adicionales: Huéspedes × 1", "Hóspedes Adicionais: Hóspedes × 1", "Extra Guests: Guests × 1"],
  "Extra Guests|Extra guests by arrangement": ["Huéspedes adicionales", "Hóspedes Adicionais", "Extra Guests"],
  "Extra Guests|Extra guests, night of 2026-12-24: tax corrected": ["Huéspedes adicionales: Noche del 24/12 · Impuesto corregido",
    "Hóspedes Adicionais: Noite de 24/12 · Imposto corrigido", "Extra Guests: Night of 2026-12-24 · Tax corrected"],
  "Rate Adjustment|Rate correction: night of 2026-12-24 reversed at 1,234.50": [
    "Ajuste de tarifa: Corrección de tarifa: Noche del 24/12 · Revertido US$1234,50",
    "Ajuste de tarifa: Correção de tarifa: Noite de 24/12 · Estornado US$1234,50",
    "Rate Adjustment: Rate correction: Night of 2026-12-24 · Reversed US$1234.50"],
  "Rate Adjustment|Rate correction: night of 2026-12-24 at 66.67": [
    "Ajuste de tarifa: Corrección de tarifa: Noche del 24/12 · US$66,67",
    "Ajuste de tarifa: Correção de tarifa: Noite de 24/12 · US$66,67",
    "Rate Adjustment: Rate correction: Night of 2026-12-24 · US$66.67"],
  "Discount|Booking discount (voucher)": ["Descuento: Cupón", "Desconto: Voucher", "Discount: Voucher"],
  "Discount|Booking discount (voucher): night of 2026-12-24 corrected": ["Descuento: Cupón · Noche del 24/12",
    "Desconto: Voucher · Noite de 24/12", "Discount: Voucher · Night of 2026-12-24"],
  "Discount|Booking discount (voucher): taken off night by night": ["Descuento: Cupón", "Desconto: Voucher", "Discount: Voucher"],
  "Discount|Booking discount (voucher) on tasa: night of 2026-12-24 corrected": ["Descuento: Cupón · tasa · Noche del 24/12",
    "Desconto: Voucher · tasa · Noite de 24/12", "Discount: Voucher · tasa · Night of 2026-12-24"],
  "Meal Plan|Breakfast Included × 2 adult(s)": ["Plan de comidas: Desayuno incluido × 2", "Plano de refeição: Café da Manhã Incluído × 2",
    "Meal Plan: Breakfast Included × 2"],
  // the lines the server writes in the desk's language (68I-2), written in es, pt, en or zh and read in each: a night,
  // its day use, one voided; the policy fees of a cancellation and a no-show, on each basis; an early departure
  "Room|Habitación 107 · Triple": ["Habitación: Habitación 107 · Triple", "Quarto: Quarto 107 · Triple", "Room: Room 107 · Triple"],
  "Room|Quarto 107 · Triple": ["Habitación: Habitación 107 · Triple", "Quarto: Quarto 107 · Triple", "Room: Room 107 · Triple"],
  "Room|Room 107 · Triple": ["Habitación: Habitación 107 · Triple", "Quarto: Quarto 107 · Triple", "Room: Room 107 · Triple"],
  "Room|Habitación 107 · Triple · day use": ["Habitación: Habitación 107 · Triple · Uso diurno", "Quarto: Quarto 107 · Triple · Uso diurno",
    "Room: Room 107 · Triple · Day use"],
  "Room|Habitación 107 · Triple · day use · full day": ["Habitación: Habitación 107 · Triple · Uso diurno · Día completo",
    "Quarto: Quarto 107 · Triple · Uso diurno · Dia Inteiro", "Room: Room 107 · Triple · Day use · Full Day"],
  "Room|Habitación 12 · Suite · day use · 3 h": ["Habitación: Habitación 12 · Suite · Uso diurno · 3 h",
    "Quarto: Quarto 12 · Suite · Uso diurno · 3 h", "Room: Room 12 · Suite · Day use · 3 h"],
  "Room|VOID: Habitación 107 · Triple - noche de más": ["Habitación: Anulado: Habitación 107 · Triple - noche de más",
    "Quarto: Anulado: Quarto 107 · Triple - noche de más", "Room: Voided: Room 107 · Triple - noche de más"],
  "Misc|Cargo por cancelación (toda la estadía)": ["Varios: Cargo por cancelación (toda la estadía)",
    "Diversos: Taxa de cancelamento (toda a estadia)", "Misc: Cancellation fee (the full stay)"],
  "Misc|Cargo por cancelación (33,33 % de la estadía)": ["Varios: Cargo por cancelación (el 33,33 % de la estadía)",
    "Diversos: Taxa de cancelamento (33,33% da estadia)", "Misc: Cancellation fee (33,33% of the stay)"],
  "Misc|Cargo por no presentación (primera noche)": ["Varios: Cargo por no presentación (primera noche)",
    "Diversos: Taxa de não comparecimento (primeira noite)", "Misc: No-show charge (first night)"],
  "Misc|Taxa de não comparecimento (estadia completa)": ["Varios: Cargo por no presentación (toda la estadía)",
    "Diversos: Taxa de não comparecimento (toda a estadia)", "Misc: No-show charge (the full stay)"],
  "Misc|Cancellation fee (First Night)": ["Varios: Cargo por cancelación (primera noche)",
    "Diversos: Taxa de cancelamento (primeira noite)", "Misc: Cancellation fee (first night)"],
  "Early Departure|Salida anticipada: 2 de 3 noche(s) sin usar al 10 % de impuesto": [
    "Salida anticipada: 2 de 3 noche(s) sin usar al 10 % de impuesto",
    "Saída antecipada: 2 de 3 noite(s) não usada(s) com 10% de imposto", "Early Departure: 2 of 3 unused night(s) at 10% tax"],
  "Early Departure|提前离店：3 个未住宿间夜中的 2 个，税率 10%": ["Salida anticipada: 2 de 3 noche(s) sin usar al 10 % de impuesto",
    "Saída antecipada: 2 de 3 noite(s) não usada(s) com 10% de imposto", "Early Departure: 2 of 3 unused night(s) at 10% tax"],
  "Cleaning Fee|VOID: Cleaning fee - cobrado dos veces": ["Cargo de limpieza: Anulado: Cargo de limpieza - cobrado dos veces",
    "Taxa de limpeza: Anulado: Taxa de limpeza - cobrado dos veces", "Cleaning Fee: Voided: Cleaning Fee - cobrado dos veces"],
  "Pet Charge|Reversal: Pets × 1": ["Cargo por mascota: Revertido: Mascotas × 1",
    "Taxa para animais de estimação: Estornado: Animais de estimação × 1", "Pet Charge: Reversed: Pets × 1"],
  "Extra Guests|2 extra guests by arrangement · split": ["Huéspedes adicionales: Huéspedes × 2 · parte dividida",
    "Hóspedes Adicionais: Hóspedes × 2 · parte dividida", "Extra Guests: Guests × 2 · split part"],
  "Allowance|Credit note CN-0007: error de cobro": ["Bonificación: Nota de crédito CN-0007: error de cobro",
    "Abatimento: Nota de crédito CN-0007: error de cobro", "Allowance: Credit note CN-0007: error de cobro"],
  "Misc|Forfeited advance (no-show)": ["Varios: Pago de la reserva retenido (no presentado)",
    "Diversos: Pagamento da reserva retido (não comparecimento)", "Misc: Forfeited advance (no-show)"],
}
const got = {}, want = {}
for (const [k, said] of Object.entries(lines)) {
  const [type, description] = k.split("|")
  for (const [i, lang] of ["es", "pt", "en"].entries()) {
    got[`${lang} ${k}`] = line(lang, type, description)
    want[`${lang} ${k}`] = said[i]
  }
}
assert.deepEqual(got, want)
// what the desk typed says what it was typed, in any language
assert.equal(chargeText("Cleaning Fee", "Limpieza extra, alfombra", say("es")), "Limpieza extra, alfombra")
assert.equal(chargeText("Misc", "Cleaning fee", say("pt")), "Cleaning fee")
assert.equal(chargeText("Pet Charge", "Pets × dos", say("es")), "Pets × dos")
assert.equal(chargeText("Room", null, say("es")), "")
// a line of another type, or a text the server never writes, stays as written (68I-2)
assert.equal(chargeText("Misc", "Habitación 107 · Triple", say("pt")), "Habitación 107 · Triple")
assert.equal(chargeText("Room", "Suite del jardín", say("pt")), "Suite del jardín")
assert.equal(chargeText("Misc", "Cargo por cancelación (lo que diga)", say("pt")), "Cargo por cancelación (lo que diga)")
assert.equal(chargeText("Misc", "Salida anticipada: 2 de 3 noche(s) sin usar al 10 % de impuesto", say("pt")),
  "Salida anticipada: 2 de 3 noche(s) sin usar al 10 % de impuesto")

// the forms chargeText reads are every one the server's translations can write (kamra/translations/*.csv): a key's
// translation, else the English; a fee's basis with its "fee basis" context, else without it, as frappe._ falls back
const csvRows = (text) => {
  const rows = []
  let row = [], cell = "", quoted = false
  for (let i = 0; i < text.length; i++) {
    const c = text[i]
    if (quoted) {
      if (c === '"' && text[i + 1] === '"') { cell += '"'; i++ } else if (c === '"') quoted = false; else cell += c
    } else if (c === '"') quoted = true
    else if (c === ",") { row.push(cell); cell = "" }
    else if (c === "\n") { row.push(cell); rows.push(row); row = []; cell = "" }
    else if (c !== "\r") cell += c
  }
  if (cell || row.length) { row.push(cell); rows.push(row) }
  return rows
}
const server = path.join(src, "../../kamra/translations")
const files = fs.readdirSync(server).filter((f) => f.endsWith(".csv")).map((f) => csvRows(fs.readFileSync(path.join(server, f), "utf8")))
const forms = (key, context) => [key, ...files.map((rows) => {
  const hit = (ctx) => rows.find((r) => r[0] === key && (r[2] || "") === ctx)?.[1]
  return (context && hit(context)) || hit("")
}).filter(Boolean)]
const keys = { room: ["Room {0}"], cancellation: ["Cancellation fee ({0})"], noShow: ["No-show charge ({0})"],
  firstNight: ["First Night", "fee basis"], fullStay: ["Full Stay", "fee basis"], share: ["{0}% of stay"],
  early: ["Early departure: {0} of {1} unused night(s) at {2}% tax"] }
assert.deepEqual(Object.keys(WRITTEN).sort(), Object.keys(keys).sort())
for (const [name, [key, context]] of Object.entries(keys))
  assert.deepEqual([...new Set(WRITTEN[name])].sort(), [...new Set(forms(key, context))].sort(), `the forms of ${key}`)
// the first night's basis said as the server writes it on the line, and the e-invoice with it (68I: «la primera noche»)
for (const lang of ["es", "pt"])
  assert.ok(WRITTEN.firstNight.includes(say(lang)("first night")), `${lang}: the first night as the server writes it`)
console.log("charge-text:check OK")
