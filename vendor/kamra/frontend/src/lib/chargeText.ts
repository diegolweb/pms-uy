/** What a line of the bill says after its type, in the language of whoever reads it (HR lote 67, L67-p-3; 68I).
 *  Kamra writes the lines it posts by itself in English (kamra/folio.py, api.py, ledger.py), and its own code and the
 *  country's tax receipt find them by that text, so the text stays as written and each screen says it with its own
 *  t(): the desk's, or the paper's when a bill is printed. `format` writes a night's date and an amount as the screen
 *  around does (raw, without it). A line the desk typed says what was typed. The few the server writes in the desk's
 *  language are read back from it (WRITTEN, 68I-2). */
type Say = (s: string, vars?: Record<string, string | number>) => string
export interface LineFormat {
  date?: (iso: string) => string
  money?: (n: number) => string
}

/** The lines the server writes in the desk's language instead of English (68I-2): a night (folio.night_text, «Habitación
 *  107 · Triple»), a cancellation or no-show fee (folio.fee_label, «Cargo por cancelación (toda la estadía)», which
 *  kamra_uy finds by how it starts) and an early departure (checkout.py, in the panel's language). Each is read by its
 *  line's type and by every form the server's translations (kamra/translations/*.csv) can have written its text in,
 *  English first, never by guessing a word; charge-text:check holds these forms to those files. A fee's basis is the
 *  policy's ("First Night", "Full Stay", "N% of stay"), translated with its "fee basis" context. */
export const WRITTEN = {
  room: ["Room {0}", "Einheit {0}", "Habitación {0}", "Quarto {0}", "客房 {0}"],
  cancellation: ["Cancellation fee ({0})", "Cargo por cancelación ({0})", "Taxa de cancelamento ({0})"],
  noShow: ["No-show charge ({0})", "Cargo por no presentación ({0})", "Taxa de não comparecimento ({0})"],
  firstNight: ["First Night", "primera noche", "primeira noite"],
  fullStay: ["Full Stay", "toda la estadía", "estadia completa"],
  share: ["{0}% of stay", "{0} % de la estadía", "{0}% da estadia"],
  early: ["Early departure: {0} of {1} unused night(s) at {2}% tax",
    "Frühe Abreise: {0} von {1} ungenutzten Nacht/Nächten bei {2} % Steuer",
    "Salida anticipada: {0} de {1} noche(s) sin usar al {2} % de impuesto",
    "Saída antecipada: {0} de {1} noite(s) não usada(s) com {2}% de imposto",
    "提前离店：{1} 个未住宿间夜中的 {0} 个，税率 {2}%"],
}
type Shape = { re: RegExp, order: number[] }
const shapes: Partial<Record<keyof typeof WRITTEN, Shape[]>> = {}
/** What fills the {0}, {1}… of the form `written` was written in, in the template's order; null if none fits. */
function read(key: keyof typeof WRITTEN, written: string): string[] | null {
  shapes[key] ??= WRITTEN[key].map((form) => {
    const order: number[] = []
    const re = form.split(/\{(\d)\}/).map((part, i) =>
      i % 2 ? (order.push(Number(part)), "(.*?)") : part.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")).join("")
    return { re: new RegExp(`^${re}$`, "s"), order }
  })
  for (const { re, order } of shapes[key]!) {
    const m = re.exec(written)
    if (!m) continue
    const args: string[] = []
    order.forEach((n, i) => { args[n] = m[i + 1] })
    return args
  }
  return null
}

/** A policy fee's basis as the server wrote it, in the reader's words (as lib/feeText says it); null if unknown. */
function feeBasis(written: string, t: Say): string | null {
  // as the server writes it on the line, and the e-invoice with it: «(primera noche)», not «(la primera noche)» (68I)
  if (WRITTEN.firstNight.includes(written)) return t("first night")
  if (WRITTEN.fullStay.includes(written)) return t("the full stay")
  const pct = read("share", written)?.[0]
  if (!pct) return null
  return Number(pct.replace(",", ".")) === 100 ? t("the full stay") : t("{pct}% of the stay", { pct })
}

const VOUCHER = /^Booking discount \(voucher\)(?: on (.+?))?(?:: night of (\S+) corrected|: taken off night by night)?$/

export function chargeText(chargeType: string | null | undefined, description: string | null | undefined,
                           t: Say, format: LineFormat = {}): string {
  const written = (description ?? "").trim()
  const night = (iso: string) => t("Night of {date}", { date: format.date ? format.date(iso) : iso })
  // an amount as Kamra wrote it (1,234.50), as the screen writes money
  const money = (s: string) => {
    const n = Number(s.replace(/,/g, ""))
    return format.money && Number.isFinite(n) ? format.money(n) : s
  }
  const inner = (s: string) => s === chargeType ? t(s) : chargeText(chargeType, s, t, format) || t(chargeType ?? "")
  let m: RegExpExecArray | null
  // a line taken off, and what it took off
  if ((m = /^VOID: (.*?) - (.*)$/s.exec(written))) return `${t("Voided")}: ${inner(m[1])} - ${m[2]}`
  if ((m = /^Reversal: (.*)$/s.exec(written))) return `${t("Reversed")}: ${inner(m[1])}`
  if ((m = /^(.*) · split$/s.exec(written))) return `${inner(m[1])} · ${t("split part")}`
  // the stay's one-time fees: the cleaning fee's says no more than its type
  if (chargeType === "Cleaning Fee" && written === "Cleaning fee") return ""
  if (chargeType === "Pet Charge" && (m = /^Pets × (\d+)$/.exec(written))) return `${t("Pets")} × ${m[1]}`
  // the extra guest agreed with the hotel, and its tax put right on a night already billed
  if (chargeType === "Extra Guests") {
    if (written === "Extra guests by arrangement") return ""
    if ((m = /^(\d+) extra guests by arrangement$/.exec(written))) return `${t("Guests")} × ${m[1]}`
    if ((m = /^Extra guests, night of (\S+): tax corrected$/.exec(written))) return `${night(m[1])} · ${t("Tax corrected")}`
  }
  // a night billed at one tax and put at another (folio.correct_charged_nights)
  if ((m = /^Rate correction: night of (\S+) reversed at ([\d,.]+)$/.exec(written)))
    return `${t("Rate correction")}: ${night(m[1])} · ${t("Reversed")} ${money(m[2])}`
  if ((m = /^Rate correction: night of (\S+) at ([\d,.]+)$/.exec(written)))
    return `${t("Rate correction")}: ${night(m[1])} · ${money(m[2])}`
  // the booking's voucher, on the room or on its levy, and a night of it put right
  if ((m = VOUCHER.exec(written))) return [t("Voucher"), m[1], m[2] && night(m[2])].filter(Boolean).join(" · ")
  if (chargeType === "Meal Plan" && (m = /^(.+) × (\d+) adult\(s\)$/.exec(written))) return `${t(m[1])} × ${m[2]}`
  // a night: «Room {n}» in the reader's words, the room type's name as the hotel calls it, and its day use
  if (chargeType === "Room") {
    const use = /^(.*?) · day use(?: · (.+))?$/s.exec(written)
    let head = use ? use[1] : written
    const cut = head.indexOf(" · ")
    const room = cut >= 0 ? read("room", head.slice(0, cut)) : null
    if (room) head = t("Room {n}", { n: room[0] }) + head.slice(cut)
    if (use || room)
      return [head, use && t("Day use"), use?.[2] && (use[2] === "full day" ? t("Full Day") : use[2])].filter(Boolean).join(" · ")
  }
  // the policy fees of a cancellation and a no-show, and an early departure's unused nights
  if (chargeType === "Misc") {
    for (const [key, fee] of [["cancellation", "Cancellation fee"], ["noShow", "No-show charge"]] as const) {
      const basis = read(key, written)
      const said = basis && feeBasis(basis[0], t)
      if (said) return `${t(fee)} (${said})`
    }
  }
  const early = chargeType === "Early Departure" ? read("early", written) : null
  if (early) return t("{nights} of {unused} unused night(s) at {rate}% tax", { nights: early[0], unused: early[1], rate: early[2] })
  if ((m = /^Credit note (\S+): (.*)$/s.exec(written))) return `${t("Credit note")} ${m[1]}: ${m[2]}`
  if (written === "Forfeited advance (no-show)") return t("Forfeited advance (no-show)")
  return description ?? ""
}
