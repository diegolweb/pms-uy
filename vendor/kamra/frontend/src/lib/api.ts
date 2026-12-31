// Thin client for Kamra's whitelisted API. Session-cookie auth via
// Frappe's /api/method/login; unauthenticated calls surface as 401/403
// and the shell shows the login screen.

// The served boot page injects the session's CSRF token as window.csrf_token
// (see kamra/www/kamra.py). Frappe enforces it on POSTs from a logged-in
// session; guests and the dev server (ignore_csrf) don't need it.
import { htmlToText } from "./utils"
import { serverLang, t as translate } from "./i18n"
import type { NightPrice } from "./nightPrices"
import * as offline from "./offline"
import { noteHotelDay } from "./stay"

function csrfToken(): string | undefined {
  const t = (window as unknown as { csrf_token?: string }).csrf_token
  return t && t !== "None" ? t : undefined
}

/** The language the panel is shown in: the server answers in it, not in the
 *  account's (kamra/panel_language.py). */
const languageHeader = () => ({ "X-Kamra-Language": serverLang() })

/** Fetch the session's current CSRF token into window.csrf_token. Signing in
 *  or out in another tab rotates it, and every POST from this tab is then
 *  refused with a 400 CSRFTokenError until the token is refreshed. Resolves
 *  false when there is no session any more. */
async function refreshCsrfToken(): Promise<boolean> {
  try {
    const res = await fetch("/api/method/kamra.api.csrf_token", { credentials: "include" })
    const token = res.ok ? ((await res.json()) as { message?: string | null }).message : null
    ;(window as unknown as { csrf_token?: string }).csrf_token = token ?? undefined
    return Boolean(token)
  } catch {
    return false
  }
}

const isCsrfError = (status: number, body: string) =>
  status === 400 && body.includes("CSRFTokenError")

// a sign-in or sign-out in one tab tells the others to take the new token
const sessionChannel = typeof BroadcastChannel !== "undefined"
  ? new BroadcastChannel("kamra-session") : null
sessionChannel?.addEventListener("message", () => { void refreshCsrfToken() })
function announceSessionChange() {
  void refreshCsrfToken()
  sessionChannel?.postMessage("changed")
}

/** Marks errors where the request never reached the server (offline, server
 * restarting). Callers keep the user's session and data intact for these. */
export function isNetworkError(err: unknown): boolean {
  return Boolean((err as { network?: boolean }).network)
}

/** Writes where twice is not the same as once and the server cannot tell the second from the first: money, a
 *  message to somebody, one more of something. Cut half way they are not sent again by themselves: whoever asked
 *  looks first. What the server does recognize (an idempotency_key, a state already changed) is not here. */
const ONCE = new Set([
  "api.post_allowance", "api.post_discount", "api.split_folio_charge", "api.share_folio_charges",
  "api.settle_group_bill", "api.refund_security_deposit", "api.withhold_security_deposit", "api.hk_post_consumable",
  "api.create_group_booking", "api.create_group_with_rooming_list", "api.create_room_block", "api.create_ticket",
  "api.add_stay_instruction", "api.hk_log_item", "api.run_night_audit",
  "api.email_booking_summary", "api.email_payment_link", "payment_receipt.email_payment_receipt",
  "ledger.issue_credit_note", "ledger.post_exchange",
  "cashier.bank_deposit", "cashier.cash_drop", "cashier.post_paid_out", "cashier.post_petty_cash",
  "receivables.create_ar_invoice", "receivables.write_off_ar_bill",
  "statements.email_company_statement", "statements.email_monthly_bill", "statements.email_statements_bulk",
  "custom_reports.email_custom_report",
  "guest_contact.start_email", "guest_contact.start_ota", "guest_contact.start_whatsapp",
  "whatsapp.reply", "channel_messages.reply",
  "laundry.request_pickup", "tickets.add_ticket_note",
].map((m) => `/api/method/kamra.${m}`))

/** `once`: not sent again by itself if the connection is cut (see ONCE). */
type Request = RequestInit & { once?: boolean }

async function doFetch(path: string, init?: Request, retried = false): Promise<any> { // eslint-disable-line @typescript-eslint/no-explicit-any -- whatever the method returns
  const token = csrfToken()
  const request = () =>
    fetch(path, {
      ...init,
      headers: {
        "Content-Type": "application/json",
        ...languageHeader(),
        ...(token ? { "X-Frappe-CSRF-Token": token } : {}),
        ...(init?.headers as Record<string, string> | undefined),
      },
      credentials: "include",
    })
  let res: Response
  const online = navigator.onLine
  try {
    res = await request()
  } catch {
    // it may have been done: the answer is what was lost (a discount's preview writes nothing)
    if (online && (init?.once || (ONCE.has(path) && !String(init?.body).includes('"preview":1')))) {
      window.dispatchEvent(new Event("kamra:offline"))
      throw Object.assign(
        new Error("The connection dropped before Kamra answered, so we don't know if this was done. Check before doing it again."),
        { network: true },
      )
    }
    // wifi blip, server restarting. One quiet retry covers most of these
    // without the user ever seeing an error.
    await new Promise((r) => setTimeout(r, 800))
    try {
      res = await request()
    } catch (err) {
      console.warn(`[kamra] network failure calling ${path}`, err)
      window.dispatchEvent(new Event("kamra:offline"))
      throw Object.assign(
        new Error("Can't reach Kamra right now. Check your connection - we'll reconnect automatically."),
        { network: true },
      )
    }
  }
  window.dispatchEvent(new Event("kamra:online"))
  if (!res.ok) {
    const body = await res.text()
    // a stale CSRF token (a sign-in in another tab): take the current one
    // and send it again once; no session left means sign in again
    if (isCsrfError(res.status, body) && !retried) {
      if (await refreshCsrfToken()) return doFetch(path, init, true)
      window.dispatchEvent(new Event("kamra:auth-error"))
    }
    // A 401/403 on anything other than the auth endpoints means the session may
    // be gone. Signal the auth layer to re-check (and redirect to /login if so)
    // instead of leaving a dead screen. Login's own 401 (wrong password) is
    // excluded so it doesn't trigger a session re-check.
    if (
      (res.status === 401 || res.status === 403) &&
      !path.includes("/api/method/login") &&
      !path.includes("user.update_password")
    ) {
      window.dispatchEvent(new Event("kamra:auth-error"))
    }
    throw httpError(res.status, body)
  }
  return res.json()
}

/** An HTTP failure whose message is already safe to show (see serverError);
 *  status and raw body ride along for callers that branch on them. */
function httpError(status: number, body: string): Error {
  const err = Object.assign(new Error(), { status, body })
  err.message = serverError(err)
  if (status >= 500) console.warn(`[kamra] server error ${status}`, body.slice(0, 2000))
  return err
}

/** Turn any API failure into one short sentence for a person. Messages from
 *  frappe.throw are written for users and pass through; tracebacks, Python
 *  exception names and raw status lines never do. */
export function serverError(e: unknown): string {
  const { status, body, network } = e as { status?: number; body?: string; network?: boolean }
  if (network) return translate((e as Error).message)
  let parsed: { exc_type?: string; exception?: string; _server_messages?: string } = {}
  try {
    parsed = body ? JSON.parse(body) : {}
  } catch {
    /* not JSON (proxy error page) */
  }
  if (status === 401 || parsed.exc_type === "SessionExpired")
    return translate("Your session ended. Please sign in again.")
  // 5xx is an unhandled crash (frappe.throw answers 4xx): the text is internals.
  // Except the 502 of a channel that refused the message: its text is the
  // channel's refusal in words (WhatsApp's 131030, Booking.com's detail)
  if (!status || status < 500 || parsed.exc_type === "AssistantChannelError") {
    try {
      const msgs = JSON.parse(parsed._server_messages ?? "[]")
      const text = msgs.length ? htmlToText(String(JSON.parse(msgs[0]).message)).trim() : ""
      if (text && !/Traceback|File ".*", line \d+/.test(text)) return translate(text)
    } catch {
      /* fall through */
    }
    // "frappe.exceptions.ValidationError: Room is occupied" -> "Room is occupied"
    const exc = String(parsed.exception ?? "").replace(/^[\w.]+(Error|Exception):\s*/, "").trim()
    if (exc && !/^[\w.]+$/.test(exc) && !exc.includes("Traceback")) return translate(exc)
  }
  if (status === 403)
    return translate("You don't have permission for that, or your session ended - sign in again if this persists.")
  if (status === 404) return translate("That record wasn't found - it may have been removed.")
  if (status === 429) return translate("Too many requests - give it a few seconds and try again.")
  if (status && status >= 500)
    return translate("Something went wrong on the server. Try again in a moment.")
  if (status) return translate("That didn't go through. Please try again.")
  console.warn("[kamra] unexpected error", e)
  return translate("Something unexpected went wrong. Try again - if it keeps happening, let your admin know.")
}

/** The second step of a sign-in: the password was right and Frappe holds it
 *  under `tmpId` until the code arrives, for `CODE_SECONDS` from `since`.
 *  `emailed`: the account has no app yet and its QR link went by email. */
export interface SecondStep {
  tmpId: string
  since: number
  emailed: boolean
}

/** Frappe keeps it 180 s (frappe.twofactor.cache_2fa_data); a little less here,
 *  for the time the answer took to arrive. */
const CODE_SECONDS = 170

async function signIn(body: Record<string, string>): Promise<SecondStep | null> {
  const r = (await doFetch("/api/method/login", { method: "POST", body: JSON.stringify(body) })) as {
    tmp_id?: string
    verification?: { method?: string }
  }
  // two-factor accounts get a 200 that opens no session: it asks for the code
  if (r.tmp_id && r.verification)
    return { tmpId: r.tmp_id, since: Date.now(), emailed: r.verification.method !== "OTP App" }
  announceSessionChange()
  return null
}

/** Open a session. Resolves to null when it is open, or to the second step
 *  the account asks for (then call loginCode). */
export const login = (usr: string, pwd: string) => signIn({ usr, pwd })

/** The second step: the code of the authenticator app. */
export const loginCode = (step: SecondStep, otp: string) => signIn({ tmp_id: step.tmpId, otp })

/** Why a sign-in was refused, in words, and whether it starts over from the
 *  password. Frappe answers 401 to a wrong password, a wrong code and a step
 *  that ran out, and 500 to a locked account. */
export function signInError(e: unknown, step: SecondStep | null): { text: string; startOver: boolean } {
  const { status, body } = e as { status?: number; body?: string }
  let parsed: { exc_type?: string; message?: string; _server_messages?: string } = {}
  try {
    parsed = body ? JSON.parse(body) : {}
  } catch {
    /* not JSON (the proxy's 429) */
  }
  if (parsed.exc_type === "SecurityException") {
    // "Your account has been locked and will resume after 300 seconds"
    const seconds = Number(/(\d+)/.exec(parsed._server_messages ?? "")?.[1] ?? 0)
    return {
      text: seconds
        ? translate("Too many failed attempts. Wait {n} min and try again.", { n: Math.ceil(seconds / 60) })
        : translate("Too many failed attempts. Wait a few minutes and try again."),
      startOver: true,
    }
  }
  if (status !== 401) return { text: serverError(e), startOver: false }
  if (!step) return { text: translate("Wrong email, username, or password."), startOver: true }
  if (Date.now() - step.since >= CODE_SECONDS * 1000 || parsed.message === "Incomplete login details")
    return { text: translate("The time to enter the code ran out. Sign in again."), startOver: true }
  return { text: translate("That code is not right. Enter the one your app shows now."), startOver: false }
}

export async function logout() {
  await doFetch("/api/method/logout", { method: "POST" })
  const store = offlineStore()
  if (store) offline.clearAll(store)
  announceSessionChange()
}

/** The Administrator's own password, with the current one. Everyone else's is
 *  set in Settings, Staff & access: the server refuses the rest. */
export async function updatePassword(opts: {
  new_password: string
  old_password: string
  logout_all_sessions?: boolean
}) {
  await doFetch("/api/method/frappe.core.doctype.user.user.update_password", {
    method: "POST",
    body: JSON.stringify({
      new_password: opts.new_password,
      old_password: opts.old_password,
      logout_all_sessions: opts.logout_all_sessions ? 1 : 0,
    }),
  })
  announceSessionChange()
}

/** A raw POST (a multipart upload, or a stream read as it arrives) that
 *  refreshes a stale CSRF token once, like doFetch. A JSON body is sent as
 *  JSON; a FormData body lets the browser set the multipart boundary. */
export async function postRaw(url: string, body: FormData | object): Promise<Response> {
  const form = body instanceof FormData
  const send = () => {
    const token = csrfToken()
    return fetch(url, {
      method: "POST",
      headers: {
        ...(form ? {} : { "Content-Type": "application/json" }),
        ...languageHeader(),
        ...(token ? { "X-Frappe-CSRF-Token": token } : {}),
      },
      body: form ? body : JSON.stringify(body),
      credentials: "include",
    })
  }
  const res = await send()
  if (res.status !== 400) return res
  const text = await res.clone().text()
  return isCsrfError(res.status, text) && await refreshCsrfToken() ? send() : res
}

/** Upload an image to Frappe's public files; resolves to its served URL.
 *  Pass doctype/docname/fieldname so Attach Image fields keep a real File
 *  link - otherwise the URL shows in the form but is easy to lose on save. */
export async function uploadFile(
  file: File,
  opts?: { doctype?: string; docname?: string; fieldname?: string; isPrivate?: boolean },
): Promise<string> {
  const fd = new FormData()
  fd.append("file", file, file.name)
  fd.append("is_private", opts?.isPrivate ? "1" : "0")
  if (opts?.doctype) fd.append("doctype", opts.doctype)
  if (opts?.docname) fd.append("docname", opts.docname)
  if (opts?.fieldname) fd.append("fieldname", opts.fieldname)
  const res = await postRaw("/api/method/upload_file", fd)
  if (!res.ok) throw httpError(res.status, await res.text())
  const out = (await res.json()) as { message?: { file_url?: string } }
  const url = out.message?.file_url
  if (!url) throw new Error("upload returned no file URL")
  return url
}

/** Upload a file to a custom Kamra endpoint (multipart), returning its result.
 *  Unlike uploadFile (Frappe's built-in upload_file, which authorises against
 *  the target doctype's own perms), this posts to a @require_roles endpoint that
 *  handles the File itself - the pattern the rest of Kamra uses. */
export async function uploadTo(
  method: string,
  file: File,
  fields: Record<string, string> = {},
): Promise<{ file_url: string; file_name: string }> {
  const fd = new FormData()
  fd.append("file", file, file.name)
  for (const [k, v] of Object.entries(fields)) fd.append(k, v)
  const res = await postRaw(`/api/method/${method}`, fd)
  if (!res.ok) throw httpError(res.status, await res.text())
  const out = (await res.json()) as {
    message?: { file_url?: string; file_name?: string }
  }
  if (!out.message?.file_url) throw new Error("upload returned no file URL")
  return out.message as { file_url: string; file_name: string }
}

export async function frappeFetch<T = unknown>(
  path: string,
  init?: Request,
): Promise<T> {
  return (await doFetch(path, init)) as T
}

/** A fresh idempotency key: one per money action, reused on its retries. */
export function newIdempotencyKey(): string {
  return typeof crypto !== "undefined" && "randomUUID" in crypto
    ? crypto.randomUUID()
    : `k-${Date.now()}-${Math.random().toString(36).slice(2)}`
}

/** The key of what is asked: the same thing asked again before it was answered keeps its key, so the server does it
 *  once. `kept` lives in the form (a ref) and is emptied when the answer arrives. `mark` goes in front of the key, for
 *  the server to read (VIRTUAL_CARD_KEY): what is asked with it is another thing. */
export function keyFor(kept: Kept, asked: unknown, mark = ""): string {
  return (kept.current[mark + JSON.stringify(asked)] ??= mark + newIdempotencyKey())
}
type Kept = { current: Record<string, string> }

export const CHARGED_BEFORE =
  "This charge was already on the bill from before the connection dropped. If this is another one just like it, post it again."
export const REFUNDED_BEFORE =
  "This refund was already made before the connection dropped. If this is another one just like it, refund it again."
export const PAID_BEFORE =
  "This payment was already recorded before the connection dropped. If this is another one just like it, record it again."
export const OTHER_PAID_BEFORE =
  "The earlier payment, from before the connection dropped, was recorded. If this is a different one, record it again."
export const ARRIVED_BEFORE =
  "This arrival was already booked before the connection dropped: nothing was booked or collected twice."

/** Post a charge, a payment or a refund with the key of what is asked (keyFor). `before`: an earlier press had already
 *  done it, so nothing was posted now and the desk has to be told. A repeat doFetch made by itself is not that: it went well the
 *  first time. Either way the caller forgets the key (forget), or all of them once a run of several is through. */
export async function postOnce<T>(kept: Kept, method: string, asked: Record<string, unknown>, mark = ""): Promise<{ before: boolean; out: T }> {
  const pressedBefore = mark + JSON.stringify(asked) in kept.current
  const out = await call<T>(method, { ...asked, idempotency_key: keyFor(kept, asked, mark) })
  return { before: pressedBefore && !!(out as { idempotent_replay?: number } | null)?.idempotent_replay, out }
}

/** `asked` was answered: the same thing asked again is another one. What is still unanswered keeps its key. */
export function forget(kept: Kept, asked: unknown, mark = "") {
  delete kept.current[mark + JSON.stringify(asked)]
}

/** The bill was read again: what already shows on it was answered, so the same thing asked again is another one. */
export function forgetShown(kept: Kept, lines: object[]) {
  const shown = new Set(lines.map((l) => (l as { idempotency_key?: string }).idempotency_key))
  for (const [asked, key] of Object.entries(kept.current)) if (shown.has(key)) delete kept.current[asked]
}

/** Before taking a payment other than the one whose answer was lost: is that one among the payments, read again? Then
 *  it is told first, for the desk may be asking for the same money by another mode. */
export async function landedMeanwhile(kept: Kept, asked: unknown, mark: string, read: () => Promise<object[]>): Promise<boolean> {
  const others = Object.entries(kept.current).filter(([was]) => was !== mark + JSON.stringify(asked)).map(([, key]) => key)
  if (!others.length) return false
  const paid = await read()
  forgetShown(kept, paid)
  // a refund that landed is no payment (its amount is below zero)
  return (paid as { idempotency_key?: string; amount?: number }[]).some(
    (l) => others.includes(String(l.idempotency_key)) && !((l.amount ?? 0) < 0))
}

/** Frappe's own (readable) cookie names the signed-in user: the offline
 *  copies are kept per user, so a shared desk PC never mixes them. */
function cookieUser(): string {
  const m = document.cookie.match(/(?:^|;\s*)user_id=([^;]*)/)
  return m ? decodeURIComponent(m[1]) : "Guest"
}

function offlineStore(): offline.Store | null {
  try {
    return window.localStorage
  } catch {
    return null
  }
}

export async function call<T = unknown>(
  method: string,
  params: Record<string, unknown> = {},
): Promise<T> {
  try {
    const data = await frappeFetch<{ message: T }>(`/api/method/${method}`, {
      method: "POST",
      body: JSON.stringify(params),
    })
    const store = offlineStore()
    if (store) offline.saveRead(store, cookieUser(), method, params, data.message, Date.now())
    // a change to a booking that annulled its payment link: whoever made it
    // has to send another (kamra.payments.annul_outdated_links)
    const notice = (data.message as { link_notice?: unknown } | null | undefined)?.link_notice
    if (typeof notice === "string" && notice) window.alert(notice)
    return data.message
  } catch (e) {
    // an outage (#228): the last copy of a read-only screen, or a safe
    // write kept to send when the server is back. Everything else fails.
    const store = offlineStore()
    if (!store || !isNetworkError(e)) throw e
    const kept = offline.loadRead<T>(store, cookieUser(), method, params)
    if (kept) {
      window.dispatchEvent(new CustomEvent("kamra:stale", { detail: kept.at }))
      return kept.data
    }
    if (offline.enqueue(store, cookieUser(), method, params, Date.now())) {
      window.dispatchEvent(new Event("kamra:queue"))
      return { ok: true, queued: true, ...params } as T
    }
    throw e
  }
}

// every successful call says "online", so replays would overlap: one at a
// time, or a queued change could be sent twice
let replaying: Promise<unknown> | null = null

/** Send the writes kept during an outage, one replay at a time. */
export function replayOffline() {
  const store = offlineStore()
  if (replaying || !store || !offline.queued(store).length) return replaying
  replaying = offline.replay(
    store,
    (method, params) => frappeFetch(`/api/method/${method}`, { method: "POST", body: JSON.stringify(params) }),
    isNetworkError,
    serverError,
  ).finally(() => {
    replaying = null
    window.dispatchEvent(new Event("kamra:queue"))
  })
  return replaying
}

/** Call an allow_guest endpoint as a guest, whoever is logged in.
 *  Public pages (booking, listings) must not ride the staff session: a CSRF
 *  token captured at page load goes stale the moment someone logs in or out
 *  in another tab, and Frappe then rejects every POST with a 400. Without
 *  the cookie there is no session, so no CSRF check and no auth redirect. */
export async function callGuest<T = unknown>(
  method: string,
  params: Record<string, unknown> = {},
): Promise<T> {
  const path = `/api/method/${method}`
  let res: Response
  try {
    // no auto-retry here: guest calls include book/pay, which must not repeat
    res = await fetch(path, {
      method: "POST",
      headers: { "Content-Type": "application/json", ...languageHeader() },
      body: JSON.stringify(params),
      credentials: "omit",
    })
  } catch (err) {
    console.warn(`[kamra] network failure calling ${path}`, err)
    window.dispatchEvent(new Event("kamra:offline"))
    throw Object.assign(
      new Error("You seem to be offline. Check your connection and try again."),
      { network: true },
    )
  }
  window.dispatchEvent(new Event("kamra:online"))
  if (!res.ok) throw httpError(res.status, await res.text())
  return ((await res.json()) as { message: T }).message
}

export interface WhoAmI {
  user: string
  full_name: string
  roles: string[]
  /** {doctype: [permission types]} from Frappe's role permissions
   *  (Role Permission Manager). Missing on an older server. */
  can?: Record<string, string[]>
}

export const whoami = () => call<WhoAmI>("kamra.api.whoami")

/** Which parts of Kamra this property runs. Empty on the server means
 *  "all of them", so an existing property is untouched. */
export const enabledModules = () =>
  call<string[]>("kamra.api.enabled_modules", {
    property: getCurrentProperty(),
  })

export interface ReservationRow {
  name: string
  guest_name: string
  room_type: string
  room_type_name?: string
  room: string | null
  status: string
  source: string
  check_in_date: string
  check_out_date: string
  nights: number
  adults: number
  children: number
  special_requests: string | null
  channel: string | null
  precheckin_status: "Not Started" | "Submitted" | "Verified" | null
  eta: string | null
  precheckin_token: string | null
  booked_by_name: string | null
  booked_by_phone: string | null
  booker_relation: string | null
  contact_preference: "Guest" | "Booker" | "Both" | null
  company: string | null
  // null: the bill could not be worked out now (another writer held it): no figure
  paid_total: number | null
  balance_due: number | null
  /** What goes back to the guest, as the booking's page says it: it costs less than was paid (73C). */
  to_give_back?: number
  /** In a group: what its main room, or a company on credit, still pays for it; above 0 the stay is not paid yet. */
  covered?: number
  covered_by?: { reservation?: string; company?: string } | null
  /** In house, in a group whose bill pays it: what the group still owes there; above 0 it is not paid yet either. */
  group_owes?: number
}

export interface RoomRow {
  name: string
  room_number: string
  room_type: string
  /** absent in a snapshot kept for offline before the server sent it */
  room_type_name?: string
  floor: string | null
  housekeeping_status: "Clean" | "Dirty" | "Inspected" | "Out of Order"
  occupancy_status: "Vacant" | "Occupied"
  // held out of service today (Room Blocks); null when sellable
  block?: { reason: string | null; to_date: string } | null
}

export interface Snapshot {
  date: string
  /** the hotel's day (lib/stay hotelToday) */
  today?: string
  /** the calendar's day: past midnight, the one after `today` until the close */
  calendar_today?: string
  business_date?: string | null
  arrivals: ReservationRow[]
  departures: ReservationRow[]
  in_house: ReservationRow[]
  rooms: RoomRow[]
  minutes_saved_30d: number
}

export interface CalendarCell {
  date: string
  available: number
  rate: number
}

export interface CalendarRow {
  room_type: string
  room_type_name: string
  total_rooms: number
  cells: CalendarCell[]
}

export interface CalendarData {
  start: string
  days: number
  dates: string[]
  room_types: CalendarRow[]
}

export interface BookingOptions {
  /** the hotel's day: the first night on sale */
  today?: string
  room_types: {
    name: string
    room_type_name: string
    base_price: number
    adults_capacity: number
    children_capacity: number
    max_extra_beds?: number
  }[]
  meal_plans: {
    name: string
    code: string
    label: string
    price_per_adult: number
    is_default: 0 | 1
  }[]
  rate_plans: {
    name: string
    rate_plan_name: string
    code: string
    is_default?: 0 | 1
  }[]
  companies: {
    name: string
    company_name: string
    negotiated_rate_plan?: string | null
  }[]
  travel_agents: { name: string; agent_name: string; commission_pct: number }[]
  ota_channels?: string[]
  /** the sites that always collect the stay themselves (Airbnb) */
  platform_collects?: string[]
  /** each OTA's default commission % (its Travel Agent record of type OTA) */
  ota_commission?: Record<string, number>
  /** may type a night's price (front desk, Revenue Manager, Hotel Admin) */
  can_set_rate?: boolean
  /** the vouchers a booking made today can use, by code */
  vouchers?: { code: string; discount_type: "Percent" | "Amount"; value: number; min_nights: number }[]
  experiences: {
    name: string
    experience_name: string
    category: string | null
    price: number
    gst_rate: number
  }[]
  property: {
    sell_message: string | null
    /** 0 when the hotel sells no day-use (hourly) stays */
    offer_day_use?: 0 | 1
    free_cancel_days: number
    cancellation_fee: "None" | "First Night" | "Full Stay"
    no_show_charge: "None" | "First Night" | "Full Stay"
    deposit_pct: number
    country: string
    pets_allowed: 0 | 1
    pet_charge: number
    pet_charge_basis: "Per stay" | "Per night"
    /** the property charges a room levy (city tax) the desk can waive per stay */
    has_levy: 0 | 1
    room_levy_label: string
    /** the property's standard times, HH:MM */
    checkin_time: string
    checkout_time: string
  }
}

export interface Quote {
  nights: number
  /** the fewest nights these dates are sold for; 0 on a day use (an older server does not send it) */
  minimum_nights?: number
  /** same-day stay: nights is 0 and one date is billed */
  day_use?: boolean
  nightly: { date: string; rate: number; gst_rate?: number; hand_set?: boolean }[]
  room_total: number
  meal_total: number
  /** the rate plan the price is on - picked, or the company's negotiated one */
  rate_plan?: string | null
  /** guests above the room's capacity, at the price agreed on the booking */
  over_capacity_total?: number
  pet_charge?: number
  /** one-time fee of the stay, before its tax */
  cleaning_fee?: number
  discount: number
  /** long-stay discount already taken off room_total */
  long_stay?: { rule: string; min_nights: number; percent: number; amount: number } | null
  /** advance the stay's dates ask for: a season's %, else the property's */
  advance?: { percent: number; season: string | null; amount: number }
  amount_before_tax: number
  tax_percent: number
  tax_amount: number
  amount_after_tax: number
  /** what cancelling would cost, judged from today by the same rules as
   * cancellation_preview - free_until is never in the past */
  cancellation?: CancellationOutlook
  /** where the country taxes what is charged to the stay's account by the
   * stay (Uruguay), the rate the bill will charge an add-on at; else each
   * add-on's own */
  account_tax_rate?: number | null
  /** what saying the guest lives here adds to the total; on a platform's sale
   * it is paid at the hotel */
  residence_tax?: number
  /** a walk-in with a foreign document and no photo of it: the tax its
   * check-in adds for want of the photo, and each night's tax % then */
  photo_missing_tax?: number
  photo_missing_rates?: number[]
}

export interface CancellationOutlook {
  free_now: boolean
  /** last free date; null while free_now means free up to arrival */
  free_until: string | null
  fee_basis: string
  /** "the first night", "50% of the stay" */
  fee_label: string
  non_refundable_season: string | null
}

export const DEMO_PROPERTY = "Kamra Demo Palace"

// Every Kamra site hosts exactly one Property. The public booking engine
// (/book) has no logged-in session to read a chosen property from, so it
// asks the site which one to show instead of assuming the demo property.
export const getDefaultProperty = () =>
  callGuest<string>("kamra.public_api.default_property")

// Active property - set by the header switcher, read at call time.
let currentProperty =
  localStorage.getItem("kamra_property") || DEMO_PROPERTY

export function getCurrentProperty() {
  return currentProperty
}

/** False in a browser that has never chosen a property: until my_properties
 *  answers, getCurrentProperty() is only DEMO_PROPERTY, which a real site does
 *  not have - asking anything of it there is a 404. */
export function hasChosenProperty() {
  return localStorage.getItem("kamra_property") !== null
}

export function setCurrentProperty(p: string) {
  currentProperty = p
  localStorage.setItem("kamra_property", p)
}

export interface PropertyRow {
  name: string
  property_name: string
  city: string | null
}

export const myProperties = () =>
  call<PropertyRow[]>("kamra.api.my_properties")

export const getSnapshot = (date?: string) =>
  call<Snapshot>("kamra.api.front_desk_snapshot", {
    property: getCurrentProperty(),
    ...(date ? { date } : {}),
  }).then((s) => {
    noteHotelDay(s.today)
    return s
  })

/** One person sleeping in the house; `name` is null while nobody wrote it down. */
export interface HousePerson {
  reservation: string
  name: string | null
  main: boolean
  /** whose booking it is */
  guest_name: string
  kind: "adult" | "child" | "infant"
  age: number | null
  room_number: string | null
  room_type_name: string | null
  check_out_date: string
}

export interface HousePeople {
  date: string
  adults: number
  children: number
  infants: number
  people: HousePerson[]
}

export const getPeopleInHouse = (date?: string) =>
  call<HousePeople>("kamra.house_people.people_in_house", {
    property: getCurrentProperty(),
    ...(date ? { date } : {}),
  })

export const getCalendar = (days = 14, startDate?: string) =>
  call<CalendarData>("kamra.api.availability_calendar", {
    property: getCurrentProperty(),
    days,
    start_date: startDate ?? null,
  })

export const getBookingOptions = () =>
  call<BookingOptions>("kamra.api.booking_options", {
    property: getCurrentProperty(),
  }).then((o) => {
    noteHotelDay(o.today)
    return o
  })

export interface QuoteParams {
  room_type: string
  check_in_date: string
  check_out_date: string
  adults: number
  children: number
  meal_plan?: string
  /** blank: the company's negotiated plan applies (server-side) */
  rate_plan?: string
  /** the Corporate Account the stay is for - prices on its negotiated plan */
  company?: string
  voucher_code?: string
  over_capacity_charge?: number
  pets?: number
  /** where the guest lives, where the country taxes by it (vocabulary
   *  asks_residence): "1" lives there, "0" does not */
  tax_resident?: "1" | "0"
  /** 1 = this stay pays no room levy (city tax) */
  levy_exempt?: number
  /** nights the desk priced by hand; the rest are priced by Kamra */
  night_prices?: NightPrice[]
  /** 1 = the desk books it below the minimum of nights: no minimum refuses it nor changes its price */
  short_stay?: number
  /** the site it was sold on: priced as a site's booking is saved */
  booked_via?: string
  /** 1 = a walk-in: its check-in comes right after (see photo_missing_tax) */
  arriving?: number
  /** the profile a walk-in is booked under; none: a new one */
  guest?: string
}

export const getQuote = (params: QuoteParams) =>
  call<Quote>("kamra.api.get_quote", { property: getCurrentProperty(), ...params })

export interface GuestHit {
  name: string
  full_name: string
  phone: string | null
  email: string | null
  vip: 0 | 1
  blacklisted: 0 | 1
  blacklist_reason?: string | null
  stays: number
  last_stay: string | null
}

export const guestSearch = (q: string) =>
  call<GuestHit[]>("kamra.api.guest_search", { q })

/** Server-side blacklist check for the guest a booking would attach to:
 *  the picked profile, else the profile matching this phone. */
export interface GuestAlert {
  guest: string | null
  full_name?: string | null
  blacklisted: 0 | 1
  blacklist_reason: string | null
  can_override?: 0 | 1
}

export const guestAlert = (params: { guest?: string; phone?: string }) =>
  call<GuestAlert>("kamra.api.guest_alert", params)

export const setGuestBlacklist = (guest: string, blacklisted: boolean, reason: string) =>
  call<{ guest: string; blacklisted: 0 | 1; blacklist_reason: string | null }>(
    "kamra.api.set_guest_blacklist",
    { guest, blacklisted: blacklisted ? 1 : 0, reason },
  )

export const createBooking = (
  params: QuoteParams & {
    guest_name: string
    phone?: string
    /** kept on the guest's profile; blank leaves the profile's own */
    email?: string
    guest?: string
    room?: string
    company?: string
    travel_agent?: string
    booking_type?: string
    booked_by_name?: string
    booked_by_phone?: string
    booker_relation?: string
    contact_preference?: string
    waitlist?: number
    over_capacity_reason?: string
    over_capacity_guests?: number
    over_capacity_charge?: number
    addons?: { experience: string; qty: number }[]
    guest_category?: string
    stay_details?: Record<string, unknown>
    instructions?: { department: string; instruction: string }[]
    /** HH:MM - a day-use slot, or the ETA / ETD of an overnight stay */
    check_in_time?: string
    check_out_time?: string
    blacklist_override_reason?: string
    /** Finance / Hotel Admin only: book past a company credit block (logged) */
    credit_override_reason?: string
    booked_via?: string
    ota_ref?: string
    ota_total?: number
    ota_commission_pct?: number
    marketing_consent?: number
    market_segment?: string
    idempotency_key?: string
    /** the total on screen: at another one the server saves nothing and says the new one */
    expected_total?: number
  },
) =>
  call<{
    reservation: string
    room: string | null
    amount_after_tax: number
    status?: string
    credit_warning?: { company: string; reasons: string[]; overridden: boolean }
  }>("kamra.api.create_booking", { property: getCurrentProperty(), ...params })

/** Request to Book: confirm the stay and take a room (refused, with the
 * reason, when the dates sold out meanwhile). */
export const acceptBookingRequest = (reservation: string, room?: string) =>
  call<{ reservation: string; status: string; room: string | null; notified: string[] }>(
    "kamra.booking_requests.accept_booking_request",
    { reservation, ...(room ? { room } : {}) },
  )

/** Request to Book: decline with a reason (sent to the guest), no fee. */
export const declineBookingRequest = (reservation: string, reason: string) =>
  call<{ reservation: string; status: string; notified: string[]; note?: string }>(
    "kamra.booking_requests.decline_booking_request",
    { reservation, reason },
  )

/** Delete a booking for real: an admin's, and only what holds nothing (actions.can_delete). */
export const deleteReservation = (reservation: string) =>
  call<{ ok: boolean; deleted: string }>("kamra.api.delete_reservation", { reservation })

/** A booking waiting for its payment (Pending Payment / Held), confirmed
 * by hand before its hold lapses. */
export const confirmPendingReservation = (reservation: string) =>
  call<{ reservation: string; status: string }>(
    "kamra.api.confirm_pending_reservation",
    { reservation },
  )

export const promoteWaitlist = (reservation: string) =>
  call<{ ok: boolean; reservation: string; room: string }>(
    "kamra.api.promote_waitlist",
    { reservation },
  )

// --- Banquets: the function business, enquiry → event order → bill ---

export type FunctionStatus =
  | "Enquiry"
  | "Tentative"
  | "Confirmed"
  | "Completed"
  | "Cancelled"
  | "Lost"

export interface BanquetMenuCourse {
  name?: string
  course: string
  dishes: string | null
  choice_of: number
  is_live_counter: 0 | 1
}
export interface BanquetMenu {
  name: string
  menu_name: string
  menu_code: string | null
  meal_period: string
  food_type: string
  service_style: string
  cuisine: string | null
  rate_per_pax: number
  min_pax: number
  gst_rate: number
  inclusions: string | null
  exclusions: string | null
  courses: BanquetMenuCourse[]
}
export interface BanquetService {
  name: string
  item_name: string
  category: string
  uom: string
  rate: number
  gst_rate: number
  chargeable: 0 | 1
  is_alcohol: 0 | 1
  on_pack_list: 0 | 1
  description: string | null
  /** units owned; 0 = not tracked on the equipment calendar */
  stock_qty?: number
}
export interface BanquetVenue {
  name: string
  venue_name: string
  venue_code: string | null
  venue_type: string
  capacity: number
  min_capacity: number
  area_sqft: number
  base_price: number
  hourly_rate: number
  min_hours: number
  gst_rate: number
  setup_styles: string | null
  amenities: string | null
}
export interface EquipmentCalendar {
  start: string
  end: string
  items: {
    item: string
    item_name: string
    category: string
    stock_qty: number
    days: {
      date: string
      confirmed: number
      tentative: number
      over: boolean
      functions: { function: string; customer_name: string; status: string; qty: number }[]
    }[]
  }[]
}
export interface BanquetCatalogue {
  menus: BanquetMenu[]
  services: BanquetService[]
  venues: BanquetVenue[]
}

export interface FunctionItem {
  name: string
  item_type: string
  item_name: string
  banquet_menu: string | null
  service_item: string | null
  description: string | null
  qty: number
  uom: string
  list_rate: number
  rate: number
  chargeable: 0 | 1
  is_alcohol: 0 | 1
  on_pack_list: 0 | 1
  tax_exempt: 0 | 1
  amount: number
  net_amount: number
  gst_rate: number
  gst_amount: number
  total: number
  notes: string | null
}
export interface PaymentTerm {
  name: string
  milestone: string
  due_date: string | null
  percent: number
  amount: number
  status: "Pending" | "Overdue" | "Received" | "Waived"
  received_on: string | null
  reference: string | null
  payment_link_url?: string | null
  guest_reminded_on?: string | null
}
export interface OpenItem {
  name: string
  title: string
  detail: string | null
  owner_side: "Hotel" | "Client"
  due_date: string | null
  price_impact: number
  status: "Open" | "Agreed" | "Dropped"
}
export interface QuoteRevision {
  name: string
  version: number
  revised_on: string
  revised_by: string
  grand_total: number
  pax: number
  change_note: string | null
}
export interface BanquetReceipt {
  name: string
  receipt_date: string
  kind: string
  mode: string
  amount: number
  reference: string | null
}
export interface FunctionAlert {
  kind: string
  urgency: "high" | "normal"
  message: string
}
export interface FunctionSheet {
  name: string
  property: string
  venue: string
  event_type: string
  event_name: string | null
  status: FunctionStatus
  enquiry_date: string
  source: string
  sales_owner: string | null
  follow_up_date: string | null
  tentative_until: string | null
  lost_reason: string | null
  event_date: string
  end_date: string | null
  start_time: string | null
  end_time: string | null
  billable_hours: number
  session: string
  setup_style: string | null
  setup_notes: string | null
  setup_from: string | null
  teardown_by: string | null
  customer_name: string
  customer_phone: string | null
  customer_email: string | null
  customer_confirmed_on: string | null
  customer_confirm_channel: string | null
  customer_confirm_outcome: string | null
  customer_confirm_notes: string | null
  company: string | null
  travel_agent: string | null
  billing_name: string | null
  gstin: string | null
  billing_address: string | null
  place_of_supply: string | null
  attendees: number
  pax_guaranteed: number
  pax_actual: number
  billable_pax: number
  rate_basis: string
  green_room: string | null
  green_room_from: string | null
  green_room_to: string | null
  green_room_complimentary: 0 | 1
  green_room_block: string | null
  venue_rental_list: number
  venue_rental: number
  subtotal: number
  discount_amount: number
  service_charge_percent: number
  service_charge: number
  taxable_amount: number
  tax_amount: number
  grand_total: number
  non_chargeable_value: number
  advance_received: number
  balance_due: number
  food_cost: number
  service_cost: number
  total_cost: number
  input_tax_credit: number
  itc_eligible: 0 | 1
  net_cost: number
  gross_margin: number
  margin_percent: number
  customer: string | null
  refundable_deposit: number
  deposit_held: number
  deposit_refunded: number
  damage_amount: number
  damage_note: string | null
  closed_out_on: string | null
  closed_out_by: string | null
  quote_version: number
  quote_sent_on: string | null
  quote_emailed_on: string | null
  quote_valid_till: string | null
  beo_number: string | null
  beo_generated_on: string | null
  contract_signed_on: string | null
  tasting_status?: "" | "Requested" | "Scheduled" | "Done" | "Waived" | null
  tasting_on?: string | null
  tasting_pax?: number | null
  tasting_chef?: string | null
  tasting_notes?: string | null
  tasting_invited_on?: string | null
  wifi_ssid?: string | null
  wifi_password?: string | null
  speed_test_mbps?: number | null
  av_notes?: string | null
  staff_male?: number | null
  staff_female?: number | null
  bar_setup?: "" | "No" | "Yes" | null
  payment_terms_note: string | null
  requirements: string | null
  beo_notes: string | null
  internal_notes: string | null
  group_booking: string | null
  folio: string | null
  posted_to_folio: 0 | 1
  items: FunctionItem[]
  selections: {
    name: string
    banquet_menu: string
    course: string | null
    dish: string | null
    dish_name: string
    food_type: string | null
    kitchen: string | null
    supplement_per_pax: number
    cost_per_portion: number
    portion_per_pax: number
    note: string | null
  }[]
  payment_terms: PaymentTerm[]
  open_items: OpenItem[]
  revisions: QuoteRevision[]
  receipts: BanquetReceipt[]
  venue_detail: Partial<BanquetVenue>
  group_detail: {
    name: string
    group_name: string
    check_in_date?: string
    check_out_date?: string
    status?: string
  } | null
  scheduled_total: number
  open_item_impact: number
  next_actions: FunctionAlert[]
}

export interface BanquetCalendarCell {
  name: string
  venue: string
  event_type: string
  event_name: string | null
  status: FunctionStatus
  event_date: string
  end_date: string | null
  start_time: string
  end_time: string
  customer_name: string
  company: string | null
  pax: number
  grand_total: number
  advance_received: number
  balance_due: number
  setup_style: string | null
  day_index: number
  day_span: number
}
export interface BanquetCalendarData {
  start: string
  days: number
  dates: string[]
  venues: (BanquetVenue & {
    bookings: BanquetCalendarCell[]
    by_date: Record<string, BanquetCalendarCell[]>
  })[]
}

export interface AvailabilityVenue extends BanquetVenue {
  available: boolean
  fits: boolean
  under_minimum: boolean
  conflicts: {
    name: string
    customer_name: string
    event_date: string
    start_time: string | null
    end_time: string | null
    status: string
    kind: "confirmed" | "tentative"
  }[]
}

export interface PipelineBucket {
  key: string
  count: number
  value: number
  pax: number
}
export interface PipelineMonth {
  month: string
  count: number
  pax: number
  confirmed_value: number
  pipeline_value: number
  lost_value: number
  received: number
  outstanding: number
  statuses: Record<string, { count: number; value: number; pax: number }>
}
export interface BanquetPipeline {
  from: string
  to: string
  months: PipelineMonth[]
  by_status: PipelineBucket[]
  by_event_type: PipelineBucket[]
  by_venue: PipelineBucket[]
  by_source: PipelineBucket[]
  totals: {
    functions: number
    confirmed_value: number
    pipeline_value: number
    outstanding: number
    conversion_rate: number | null
    /** each stage at its odds: Enquiry 20%, Tentative 50%, Confirmed 100% */
    weighted_value?: number
  }
  lost_reasons: { reason: string; count: number }[]
}

export interface ReminderRow {
  function: string
  customer_name: string
  venue: string
  event_date: string
  status: FunctionStatus
  grand_total: number
  balance_due: number
  sales_owner: string | null
  alerts: FunctionAlert[]
}

export type DocumentKind = "quote" | "contract" | "beo" | "pack_list" | "invoice"
export interface BanquetDocument {
  header: {
    kind: DocumentKind
    title: string
    number: string
    is_final: boolean
    function: string
    reference: string
    issued_on: string | null
    version: number
    printed_on: string
    valid_till: string | null
    beo_number: string | null
    amount_in_words: string
    service_code_label: string
    footer: string | null
    invoice_footer?: string | null
    place_of_supply: string | null
    tax_label: string
    tax_id_label: string
  }
  property: Record<string, string | null>
  customer: Record<string, string | null>
  event: Record<string, string | number | boolean | null>
  totals: {
    subtotal: number
    discount: number
    taxable: number
    tax: number
    grand_total: number
    complimentary_value: number
    received: number
    balance_due: number
    tax_summary: { gst_rate: number; taxable: number; tax: number }[]
  }
  lines: (FunctionItem & { service_code: string | null })[]
  complimentary: (FunctionItem & { service_code: string | null })[]
  tax_breakup?: {
    rate: number
    taxable: number
    total_tax: number
    parts: { label: string; rate: number; amount: number }[]
  }[]
  terms: Omit<PaymentTerm, "name" | "received_on">[]
  terms_note: string | null
  open_items: Omit<OpenItem, "name">[]
  requirements: string | null
  menus?: {
    menu_name: string
    menu_code: string | null
    meal_period: string
    food_type: string
    service_style: string
    cuisine: string | null
    pax: number
    chargeable: boolean
    inclusions: string | null
    exclusions: string | null
    courses: BanquetMenuCourse[]
  }[]
  notes?: string | null
  pack?: {
    deliver_by: string
    collect_after: string | null
    venue: string
    total_items: number
    groups: {
      group: string
      items: {
        item_name: string
        qty: number
        uom: string
        chargeable: boolean
        notes: string | null
        description: string | null
      }[]
    }[]
  }
  signatures?: { for: string; role: string }[]
  signed_on?: string | null
  receipts?: { date: string; kind: string; mode: string; amount: number; reference: string | null }[]
}


export interface MonthCell {
  name: string
  venue: string
  session: string
  status: FunctionStatus
  event_date: string
  end_date: string | null
  customer_name: string
  event_type: string
  event_name: string | null
  grand_total: number
  balance_due: number
  pax: number
  spans_day: boolean
}
export interface MonthAvailability {
  month: string
  start: string
  end: string
  dates: string[]
  utilisation: number
  venues: BanquetVenue[]
  rows: {
    venue: string
    venue_name: string
    venue_type: string
    capacity: number
    base_price: number
    session: string
    sold_days: number
    by_date: Record<string, MonthCell[]>
  }[]
}

export interface RegisterRow {
  name: string
  event_date: string
  end_date: string | null
  session: string
  status: FunctionStatus
  customer_name: string
  company: string | null
  customer_phone: string | null
  venue: string
  event_type: string
  event_name: string | null
  pax: number
  rate_per_pax: number
  subtotal: number
  discount_amount: number
  service_charge: number
  tax_amount: number
  grand_total: number
  advance_received: number
  balance_due: number
  food_cost: number
  service_cost: number
  total_cost: number
  input_tax_credit: number
  itc_eligible: 0 | 1
  net_cost: number
  gross_margin: number
  margin_percent: number
  customer: string | null
  refundable_deposit: number
  deposit_held: number
  deposit_refunded: number
  damage_amount: number
  damage_note: string | null
  closed_out_on: string | null
  closed_out_by: string | null
  quote_version: number
  source: string | null
  lost_reason: string | null
  /** receipts register only */
  parent?: string
  receipt_date?: string
  kind?: string
  mode?: string
  amount?: number
  signed_amount?: number
  reference?: string | null
}
export interface RegisterRollup {
  key: string
  count: number
  pax: number
  value: number
  received: number
}
export interface BanquetRegister {
  register: string
  title: string
  from: string
  to: string
  rows: RegisterRow[]
  totals: {
    count: number
    pax?: number
    value: number
    received?: number
    outstanding?: number
  }
  by_mode?: { mode: string; amount: number }[]
  by_venue?: RegisterRollup[]
  by_event_type?: RegisterRollup[]
  by_session?: RegisterRollup[]
  by_source?: RegisterRollup[]
}

export interface ReceiptDocument {
  header: {
    title: string
    reference: string
    receipt_no: string
    date: string
    printed_on: string
    amount_in_words: string
  }
  property: Record<string, string | null>
  customer: Record<string, string | null>
  event: Record<string, string | number | null>
  receipt: {
    kind: string
    mode: string
    amount: number
    reference: string | null
    received_by: string | null
  }
  running: {
    grand_total: number
    received: number
    deposit_held: number
    balance_due: number
  }
}

export interface MenuCard {
  header: { title: string; reference: string; printed_on: string }
  property: Record<string, string | null>
  event: Record<string, string | number | null>
  menus: NonNullable<BanquetDocument["menus"]>
  extras: {
    item_name: string
    description: string | null
    qty: number
    uom: string
    chargeable: boolean
  }[]
  notes: string | null
  signatures: { for: string; role: string }[]
}


export interface RecipeRow {
  name?: string
  ingredient: string
  qty: number
  note: string | null
}
export interface BanquetDish {
  name: string
  dish_name: string
  course_type: string
  food_type: string
  kitchen: string
  portion_per_pax: number
  cost_per_portion: number
  allergens: string | null
  description: string | null
  recipe: RecipeRow[]
}
export interface DishOption {
  dish: string
  dish_name: string
  food_type: string | null
  kitchen: string | null
  allergens: string | null
  cost_per_portion: number
  portion_per_pax: number
  supplement_per_pax: number
  is_default: boolean
  chosen: boolean
}
export interface MenuChoices {
  menu: string
  menu_name: string
  meal_period: string
  courses: {
    course: string
    choice_of: number
    is_live_counter: boolean
    free_text: string | null
    options: DishOption[]
    chosen_count: number
  }[]
}
export interface MenuCost {
  menu: string
  menu_name: string
  rate_per_pax: number
  cost_per_pax: number
  margin_per_pax: number
  margin_percent: number
  courses: { course: string; dishes: number; cost_per_pax: number; costed: boolean }[]
  uncosted_courses: string[]
}
export interface KitchenIndent {
  function: string
  customer_name: string
  event_date: string
  session: string
  venue: string
  pax: number
  total_cost: number
  shortfall_lines: number
  uncosted: string[]
  ingredients: {
    ingredient: string
    ingredient_name: string
    category: string | null
    uom: string
    required: number
    /** What this function has already had off the shelf, and what is left. */
    issued: number
    to_issue: number
    on_hand: number
    short_by: number
    cost: number
    for_dishes: string[]
  }[]
  by_kitchen: {
    kitchen: string
    dishes: {
      dish: string
      course: string
      food_type: string | null
      portions: number
      note: string | null
    }[]
  }[]
}
export interface FunctionEconomics {
  function: string
  pax: number
  revenue: {
    subtotal: number
    discount: number
    service_charge: number
    taxable: number
    tax: number
    grand_total: number
    complimentary: number
    supplementary: number
  }
  cost: {
    food: number
    service: number
    total: number
    input_tax: number
    itc_eligible: boolean
    net: number
  }
  margin: { gross: number; percent: number; per_pax: number }
  lines: {
    row: string
    item_name: string
    item_type: string
    uom: string
    quoted_qty: number
    actual_qty: number | null
    variance: number
    rate: number
    amount: number
    net_amount: number
    cost_rate: number
    cost_amount: number
    input_tax: number
    margin: number
    chargeable: boolean
    is_supplementary: boolean
  }[]
  uncosted_lines: string[]
}
export interface CustomerProfile {
  found: boolean
  guest?: {
    name: string
    full_name: string
    phone: string | null
    email: string | null
    vip: 0 | 1
    guest_notes: string | null
    guest_category: string | null
    city: string | null
    blacklisted: 0 | 1
    blacklist_reason: string | null
  }
  functions?: {
    name: string
    event_date: string
    event_type: string
    event_name: string | null
    venue: string
    session: string
    status: FunctionStatus
    grand_total: number
    balance_due: number
    company: string | null
  }[]
  stats?: {
    functions: number
    won: number
    lifetime_value: number
    average_value: number
    average_pax: number
    outstanding: number
    usual_venue: string | null
    usual_event: string | null
    room_stays: number
    last_event: string | null
  }
}

export interface LinkableGroup {
  name: string
  group_name: string
  company: string | null
  check_in_date: string
  check_out_date: string
  status: string
  /** already tied to another function */
  taken: boolean
}

const banquetCall = <T,>(method: string, params: Record<string, unknown> = {}) =>
  call<T>(`kamra.banquet.${method}`, {
    property: getCurrentProperty(),
    ...params,
  })

export const banquet = {
  catalogue: () => banquetCall<BanquetCatalogue>("banquet_catalogue"),
  saveMenu: (params: Record<string, unknown>) =>
    banquetCall<{ ok: boolean; name: string }>("save_banquet_menu", params),
  deleteMenu: (name: string) =>
    call<{ ok: boolean }>("kamra.banquet.delete_banquet_menu", { name }),
  saveService: (params: Record<string, unknown>) =>
    banquetCall<{ ok: boolean; name: string }>("save_service_item", params),
  deleteService: (name: string) =>
    call<{ ok: boolean }>("kamra.banquet.delete_service_item", { name }),

  createEnquiry: (params: Record<string, unknown>) =>
    banquetCall<{ ok: boolean; function: string; grand_total: number }>(
      "create_enquiry",
      params,
    ),
  sheet: (fn: string) =>
    call<FunctionSheet>("kamra.banquet.function_sheet", { function: fn }),
  update: (fn: string, fields: Record<string, unknown>) =>
    call<{ ok: boolean; grand_total: number; balance_due: number }>(
      "kamra.banquet.update_function",
      { function: fn, fields },
    ),
  setStatus: (fn: string, status: FunctionStatus, reason?: string) =>
    call<{ ok: boolean; status: FunctionStatus; from: string }>(
      "kamra.banquet.set_status",
      { function: fn, status, reason: reason ?? null },
    ),
  /** Completed -> Confirmed, with a reason (Revenue Manager / Finance /
   *  Hotel Admin only; logged). */
  reopen: (fn: string, reason: string) =>
    call<{ ok: boolean; status: FunctionStatus }>(
      "kamra.banquet.reopen_function",
      { function: fn, reason },
    ),
  linkableGroups: (fn: string) =>
    call<LinkableGroup[]>("kamra.banquet.linkable_groups", { function: fn }),
  linkGroup: (fn: string, group: string | null) =>
    call<{ ok: boolean; group_booking: string | null }>(
      "kamra.banquet.link_group",
      { function: fn, group_booking: group },
    ),

  addMenu: (fn: string, menu: string, opts: Record<string, unknown> = {}) =>
    call("kamra.banquet.add_menu", { function: fn, menu, ...opts }),
  addService: (fn: string, service: string, opts: Record<string, unknown> = {}) =>
    call("kamra.banquet.add_service", {
      function: fn,
      service_item: service,
      ...opts,
    }),
  saveItems: (fn: string, items: Partial<FunctionItem>[]) =>
    call("kamra.banquet.save_items", { function: fn, items }),
  removeItem: (fn: string, row: string) =>
    call("kamra.banquet.remove_item", { function: fn, row }),

  negotiate: (fn: string, params: Record<string, unknown>) =>
    call<{
      ok: boolean
      was: number
      now: number
      moved_by: number
      changes: string[]
    }>("kamra.banquet.negotiate", { function: fn, ...params }),
  saveOpenItems: (fn: string, rows: Partial<OpenItem>[]) =>
    call("kamra.banquet.save_open_items", { function: fn, rows }),
  setPaymentTerms: (fn: string, terms: Partial<PaymentTerm>[], note?: string) =>
    call("kamra.banquet.set_payment_terms", {
      function: fn,
      terms,
      note: note ?? null,
    }),
  defaultPaymentTerms: (fn: string) =>
    call("kamra.banquet.default_payment_terms", { function: fn }),
  recordReceipt: (fn: string, params: Record<string, unknown>) =>
    call<{ ok: boolean; received: number; balance_due: number }>(
      "kamra.banquet.record_receipt",
      { function: fn, ...params },
    ),
  assignGreenRoom: (fn: string, params: Record<string, unknown>) =>
    call("kamra.banquet.assign_green_room", { function: fn, ...params }),

  availability: (params: Record<string, unknown>) =>
    banquetCall<{ venues: AvailabilityVenue[] }>("venue_availability", params),
  calendar: (startDate?: string, days = 31) =>
    banquetCall<BanquetCalendarData>("banquet_calendar", {
      start_date: startDate ?? null,
      days,
    }),
  pipeline: (params: Record<string, unknown> = {}) =>
    banquetCall<BanquetPipeline>("banquet_pipeline", params),
  reminders: (days = 30) =>
    banquetCall<{ count: number; functions: ReminderRow[] }>(
      "banquet_reminders",
      { days },
    ),

  // the buy side: dishes, recipes, what a plate costs
  dishes: (courseType?: string) =>
    banquetCall<BanquetDish[]>("dish_library", {
      course_type: courseType ?? null,
    }),
  saveDish: (params: Record<string, unknown>) =>
    banquetCall<{ ok: boolean; name: string; cost_per_portion: number }>(
      "save_dish",
      params,
    ),
  deleteDish: (name: string) =>
    call<{ ok: boolean }>("kamra.banquet.delete_dish", { name }),
  recostDishes: () =>
    banquetCall<{ ok: boolean; recosted: number }>("recost_dishes"),
  menuCost: (menu: string, pax?: number) =>
    call<MenuCost>("kamra.banquet.menu_cost", { menu, pax: pax ?? 0 }),

  // what the customer chose
  menuChoices: (fn: string, menu: string) =>
    call<MenuChoices>("kamra.banquet.menu_choices", { function: fn, menu }),
  composeMenu: (fn: string, menu: string, picks: Record<string, unknown>[]) =>
    call<{
      ok: boolean
      chosen: number
      cost_per_pax: number
      supplement_per_pax: number
      grand_total: number
      margin_percent: number
    }>("kamra.banquet.compose_menu", { function: fn, menu, picks }),

  // the kitchen, and the night itself
  /** `outlet` counts on hand and short on that outlet's shelf only. */
  indent: (fn: string, outlet?: string) =>
    call<KitchenIndent>("kamra.banquet.kitchen_indent", { function: fn, ...(outlet ? { outlet } : {}) }),
  issueIndent: (fn: string, outlet: string) =>
    call<{ ok: boolean; issued: number }>("kamra.banquet.issue_indent", {
      function: fn,
      outlet,
    }),
  recordConsumption: (
    fn: string,
    rows: Record<string, number>,
    paxActual?: number,
  ) =>
    call<{ ok: boolean; grand_total: number; changes: string[] }>(
      "kamra.banquet.record_consumption",
      { function: fn, rows, pax_actual: paxActual ?? null },
    ),
  addSupplementary: (fn: string, params: Record<string, unknown>) =>
    call<{ ok: boolean; grand_total: number; supplementary_total: number }>(
      "kamra.banquet.add_supplementary",
      { function: fn, ...params },
    ),
  economics: (fn: string) =>
    call<FunctionEconomics>("kamra.banquet.function_economics", {
      function: fn,
    }),

  // the customer as a person, not a string
  linkCustomer: (fn: string, guest?: string) =>
    call<{ ok: boolean; customer: string; customer_name: string }>(
      "kamra.banquet.link_customer",
      { function: fn, guest: guest ?? null },
    ),
  customerProfile: (params: { guest?: string; phone?: string }) =>
    banquetCall<CustomerProfile>("customer_profile", {
      guest: params.guest ?? null,
      phone: params.phone ?? null,
    }),

  closeOut: (fn: string, params: Record<string, unknown>) =>
    call<{
      ok: boolean
      status: FunctionStatus
      damage: number
      refunded: number
      deposit_held: number
      balance_due: number
    }>("kamra.banquet.close_out", { function: fn, ...params }),
  receiptDocument: (fn: string, receipt: string) =>
    call<ReceiptDocument>("kamra.banquet.receipt_document", {
      function: fn,
      receipt,
    }),
  menuCard: (fn: string) =>
    call<MenuCard>("kamra.banquet.menu_card", { function: fn }),
  monthAvailability: (month?: string) =>
    banquetCall<MonthAvailability>("month_availability", {
      month: month ?? null,
    }),
  register: (register: string, fromDate?: string, toDate?: string) =>
    banquetCall<BanquetRegister>("banquet_register", {
      register,
      from_date: fromDate ?? null,
      to_date: toDate ?? null,
    }),

  document: (fn: string, kind: DocumentKind) =>
    call<BanquetDocument>("kamra.banquet.banquet_document", {
      function: fn,
      kind,
    }),
  generateQuote: (fn: string, validDays = 15, note?: string) =>
    call<BanquetDocument>("kamra.banquet.generate_quote", {
      function: fn,
      valid_days: validDays,
      note: note ?? null,
    }),
  sendQuotation: (fn: string, channels: string[] = ["email"]) =>
    call<{
      ok: boolean
      sent: string[]
      quote_emailed_on: string
      quote_version: number
    }>("kamra.banquet_ops.send_quotation", {
      function: fn,
      channels,
    }),
  recordGuestResponse: (
    fn: string,
    outcome: "Confirmed" | "Changes Requested" | "Declined",
    opts?: { channel?: string; notes?: string; confirmStatus?: boolean },
  ) =>
    call<{
      ok: boolean
      customer_confirmed_on: string
      customer_confirm_outcome: string
      customer_confirm_channel: string
      status: { ok: boolean; status: string } | null
    }>("kamra.banquet_ops.record_guest_response", {
      function: fn,
      outcome,
      channel: opts?.channel ?? "Phone",
      notes: opts?.notes ?? null,
      confirm_status: opts?.confirmStatus ? 1 : 0,
    }),
  functionTasks: (fn: string) =>
    call<{
      function: string
      open: number
      done: number
      total: number
      departments: {
        department: string
        tasks: {
          name: string
          department: string
          title: string
          due_date: string | null
          status: string
          completed_on: string | null
          completed_by: string | null
        }[]
      }[]
    }>("kamra.banquet_ops.function_tasks", { function: fn }),
  scheduleTasting: (fn: string, tastingOn: string, opts?: { pax?: number; chef?: string; notes?: string }) =>
    call<{ ok: boolean; tasting_status: string; tasting_on: string; emailed: boolean }>(
      "kamra.banquet_ops.schedule_tasting",
      { function: fn, tasting_on: tastingOn, pax: opts?.pax ?? null, chef: opts?.chef ?? null, notes: opts?.notes ?? null },
    ),
  recordTasting: (fn: string, outcome: "Done" | "Waived", notes?: string) =>
    call<{ ok: boolean; tasting_status: string }>("kamra.banquet_ops.record_tasting", {
      function: fn, outcome, notes: notes ?? null,
    }),
  sendPaymentLink: (fn: string, term: string, channels: string[] = ["email"]) =>
    call<{ url: string; amount: number; currency: string; sent: string[]; test_mode: boolean }>(
      "kamra.banquet_ops.send_payment_link", { function: fn, term, channels },
    ),
  equipmentCalendar: (startDate?: string, days = 30) =>
    call<EquipmentCalendar>("kamra.banquet_ops.equipment_calendar", {
      property: getCurrentProperty(), start_date: startDate ?? null, days,
    }),
  completeFunctionTask: (task: string, done = true) =>
    call<{ ok: boolean; name: string; status: string }>(
      "kamra.banquet_ops.complete_function_task",
      { task, done: done ? 1 : 0 },
    ),
  generateBeo: (fn: string) =>
    call<BanquetDocument>("kamra.banquet.generate_beo", { function: fn }),
  generateInvoice: (fn: string) =>
    call<BanquetDocument>("kamra.banquet.generate_invoice", { function: fn }),
  postToFolio: (fn: string, folio?: string) =>
    call<{
      ok: boolean
      folio: string
      posted: { item_name: string; amount: number }[]
      settle_separately: { item_name: string; amount: number }[]
      note: string | null
    }>("kamra.banquet.post_to_folio", { function: fn, folio: folio ?? null }),
}

// --- Assistant conversations (full-page module) ---
export interface ChatMsg {
  role: "user" | "assistant"
  content: string
  actions?: { tool: string; ok: boolean }[]
  /** Stays and quotes the turn touched (kamra.assistant._turn_cards). */
  cards?: import("../components/AgentCards").AgentCard[]
  /** Tap answers under a guided question (components/AgentGuide). */
  choices?: import("../components/AgentGuide").Choice[]
}
export interface ConversationSummary {
  name: string
  title: string
  modified: string
}
export const listConversations = () =>
  call<ConversationSummary[]>("kamra.assistant.list_conversations", {
    property: getCurrentProperty(),
  })
export const getConversation = (name: string) =>
  call<{ name: string; title: string; messages: ChatMsg[] }>(
    "kamra.assistant.get_conversation",
    { name },
  )
export const createConversation = (title?: string) =>
  call<{ name: string; title: string }>("kamra.assistant.create_conversation", {
    property: getCurrentProperty(),
    title: title ?? "New chat",
  })
export const saveConversation = (
  name: string,
  messages: ChatMsg[],
  title?: string,
) =>
  call<{ ok: boolean }>("kamra.assistant.save_conversation", {
    name,
    messages,
    title: title ?? null,
  })
export const deleteConversation = (name: string) =>
  call<{ ok: boolean }>("kamra.assistant.delete_conversation", { name })

// --- Changes the messaging assistant proposes (kamra.assistant_changes) ---
// The desk sees them in the conversation (components/AssistantChange): see
// with reply_messages, apply a refund or a fee and undo with handle_stays.
export type ChangeKind = "arrival" | "note" | "dates" | "cancel"
export type ChangeState =
  | "proposed"
  | "awaiting_holder"
  | "awaiting_payment"
  | "needs_staff"
  | "applied"
  | "rejected"
  | "expired"
  | "failed"
  | "undone"
export interface ChangeStay {
  check_in: string
  check_out: string
  nights: number
  total: number
}
export interface ChangePreview {
  current: ChangeStay
  /** null for a cancellation */
  new: ChangeStay | null
  difference: number
  currency: string
  money: "none" | "pay" | "refund"
  fee: number
  /** what goes back to the holder for real (0 with nothing paid); the
   *  request's refund_due once a person has to apply it */
  refund?: number
  free_until: string | null
}
export interface ChangeEvent {
  at: string
  what: string
  who: string
}
export interface ChangeDetail {
  request: string
  kind: ChangeKind
  state: ChangeState
  code: string | null
  reservation: string | null
  reference: string | null
  channel: "ota" | "whatsapp"
  conversation: string
  /** 0 a booking reference (the link goes to its email only), 1 the
   *  booking's own conversation, 2 the holder confirmed with the link */
  link_level: number
  payload: { eta?: string; text?: string; check_in?: string; check_out?: string }
  preview: ChangePreview | null
  amount_due: number
  refund_due: number
  expires_at: string | null
  applied_at: string | null
  applied_by: string | null
  events: ChangeEvent[]
  can_undo: boolean
}
/** A conversation's change requests, newest first: just enough to pick the
 *  ones the desk follows (the card asks change_detail). */
export interface ChangeRow {
  name: string
  modified: string
  state: ChangeState
  draft_id: string | null
  events: string | null
}
export const conversationChanges = (property: string, channel: string, conversation: string) =>
  frappeFetch<{ data: ChangeRow[] }>(
    `/api/resource/${encodeURIComponent("Assistant Change Request")}?${new URLSearchParams({
      fields: JSON.stringify(["name", "modified", "state", "draft_id", "events"]),
      filters: JSON.stringify([
        ["property", "=", property],
        ["channel", "=", channel],
        ["conversation", "=", conversation],
      ]),
      order_by: "modified desc",
      limit_page_length: "12",
    })}`,
  ).then((r) => r.data ?? [])
export const changeDetail = (request: string) =>
  call<ChangeDetail>("kamra.assistant_changes.change_detail", { request })
/** needs_staff: new dates with money back (applied and refunded in one step,
 *  refund_folio_payment's permission and PIN) or a cancellation with a fee
 *  (waive_fee is the manager's). */
export const approveChange = (request: string, waiveFee = false) =>
  call<{ state: ChangeState; refunded?: number; fee?: number }>(
    "kamra.assistant_changes.approve_change",
    { request, waive_fee: waiveFee ? 1 : 0 },
  )
export const undoChange = (request: string) =>
  call<{ state: ChangeState }>("kamra.assistant_changes.undo_change", { request })

export const checkIn = (reservation: string) =>
  call("kamra.api.check_in", { reservation })

export const checkOut = (reservation: string) =>
  call("kamra.api.check_out", { reservation })

export const setHousekeepingStatus = (room: string, status: string) =>
  call("kamra.api.set_housekeeping_status", { room, status })

/** Where the guest lives, where the property's country taxes a stay by it
 *  (kamra.localization guest_residence). */
export interface TaxResidence {
  home_country: string
  /** what was said at booking */
  declared: "resident" | "non_resident" | null
  /** the guest's country of residence, once the desk has it */
  country: string | null
  /** still before check-in: the booking can take it */
  can_declare: boolean
  /** check-in cannot go on without it */
  missing: boolean
  /** the tax the stay carries only because the photo of a foreign document is
   *  not on file; null when nothing is at stake */
  photo_missing_tax?: number | null
  /** what the question is about: where the guest lives, or the country that
   *  issued the guest's ID document (Uruguay taxes by it). `country` is then
   *  that country, and "resident" means a document from `home_country`. */
  basis?: ResidenceBasis
}

export type ResidenceBasis = "residence" | "document"

/** The currency the tax invoice of a stay goes out in, where the country pack
 *  lets the desk pick it (kamra.localization.invoice_currency). Prices and the
 *  folio stay in the property's currency. */
export interface InvoiceCurrency {
  title: string
  /** why the proposal */
  text: string
  options: { code: string; label: string; note: string }[]
  /** the code proposed */
  currency: string
}

export interface ReservationDetail {
  name: string
  residence?: TaxResidence | null
  /** set when the stay is one room of a group booking */
  group: { name: string; group_name: string; rooms: number; to_check_in: number } | null
  status: string
  source: string | null
  channel: string | null
  booking_type: string | null
  property: string
  check_in_date: string
  check_out_date: string
  nights: number
  adults: number
  children: number
  room: string | null
  room_type: string | null
  room_type_name: string | null
  meal_plan: string | null
  /** The meal plan's label - meal_plan is its internal ID. */
  meal_plan_name?: string | null
  rate_plan: string | null
  special_requests: string | null
  /** What the guest asked for by message, still to do. */
  open_requests?: { name: string; subject: string }[]
  eta: string | null
  /** Flagged late: the night audit holds it as Due In, not a no-show. */
  late_arrival?: number
  /** Everyone on the register and when each arrived / left */
  occupants?: { full_name: string; arrived_at: string | null; left_at: string | null }[]
  /** Set when an early check-out shortened the stay */
  booked_check_out_date?: string | null
  early_departure_reason?: string | null
  /** Room rate confirmed per night at booking - what the folio bills. */
  night_rates?: { date: string; rate: number; demand_premium_pct: number }[]
  /** What a voucher takes off those rates: `percent`, or null when it takes `amount` off the whole stay; `share`, the part of each night. */
  voucher?: { code: string; percent: number | null; amount: number; share: number } | null
  precheckin_status: string | null
  precheckin_token: string | null
  amount_after_tax: number
  advance_paid: number
  company: string | null
  travel_agent: string | null
  room_number: string | null
  folio_name: string | null
  money: {
    total: number
    paid: number
    due: number
    has_folio: boolean
    // "folio" once the stay has started or ended with a folio; "none" when
    // a no-show / cancellation never opened one (nothing owed); "ota" when
    // the platform collected the room and the guest is not in yet (HR-380)
    source?: "folio" | "booking" | "none" | "ota" | "group"
    /** No-show / cancelled with no folio: the advance to hand back. */
    refund_due?: number
    /** What of `paid` the desk took outside the bills before the stay leaves (Caja Mayor, D-HR-172), and where; `over`, what is left there beyond what the stay owes (68J). */
    /** `written`, the amount the desk wrote on it, in its currency (68N: the line says that, not what it settles now); `beyond`, what it settles beyond that amount (`card`: the virtual card charged there, the platform's sale and the guest's tax on it; else what the stay owed) */
    /** `card_back`, what of it goes back to the virtual card charged there, and `card_text`, that written in the currency it was charged in when not the property's, as the check-out says it (review 68d) */
    outside?: { amount: number; by: string | null; over?: { amount: number; by?: string | null; text?: string | null; movement?: string }; written?: string; beyond?: { amount: number; card?: boolean }; card_back?: number; card_text?: string; card_movement?: string | null }
    /** What its group's main room, or a company on credit (its group's or its own), still pays for it (paid is money that came in). */
    covered?: number
    covered_by?: { reservation?: string; company?: string }
    /** The group's main room: what its due holds of the other rooms'. */
    for_others?: number
    /** In house or gone, in a group whose bill pays it: what the group still owes, which this room's check-out does not ask for. */
    group_owes?: number
    /** In house, its bill could not be worked out now (another request was saving it): no figure is right. */
    unknown?: boolean
  }
  /** Who collects a channel booking and what is left to take or give back (HR-380); null otherwise. */
  collection?: PlatformCollection | null
  /** Deposit before arrival (#114): expected by policy, received, still due. */
  deposit: import("../components/DepositPanel").DepositState
  /** the refundable security (damage) deposit; null if it could not be read */
  security_deposit: import("../components/SecurityDepositPanel").SecurityDepositState | null
  guest: {
    name: string
    full_name: string
    phone: string | null
    email: string | null
    vip: 0 | 1
    blacklisted: 0 | 1
    stays: number
    last_stay: string | null
  } | null
  booker: {
    name: string
    phone: string | null
    relation: string | null
    contact_preference: string | null
  } | null
  cancellation: {
    reason: string | null
    note: string | null
    number: string | null
    fee: number
    cancelled_on: string | null
  } | null
  id_document: string | null
  /** what this user may open of them, the occupants' and the profile's too */
  documents?: StayDocument[]
  id_document_source: string | null
  id_document_on: string | null
  id_document_discarded: 0 | 1
  precheckin_verified_by: string | null
  precheckin_verified_on: string | null
  actions: {
    can_check_in: boolean
    can_check_out: boolean
    can_cancel: boolean
    can_no_show?: boolean
    can_amend: boolean
    can_reinstate: boolean
    /** same-day check-in with nothing on the bill (api.reverse_check_in) */
    can_reverse_check_in?: boolean
    /** cancelled or never confirmed, holding nothing: an admin may delete it (api.delete_reservation) */
    can_delete?: boolean
    /** waiting for its payment: confirm by hand (confirm_pending_reservation) */
    can_confirm?: boolean
  }
  /** When an unpaid hold is released on its own (Pending Payment / Held only) */
  hold_expires_on?: string | null
  /** money on its group's bill: while there is any, it does not lapse */
  group_paid?: number
  /** money on its own bills (Pending Payment / Held only): with group_paid, what keeps it from lapsing */
  paid_on_bills?: number
  /** Things the desk should see but which must never gate an arrival. Kept
   *  apart from `actions` on purpose: a missing ID is a warning, not a
   *  capability, and conflating the two is how check-in quietly gets blocked. */
  warnings: {
    id_document_missing: boolean
    id_unverified: boolean
  }
  /** Soft-required check-in steps still open (finish after the guest is in). */
  checkin_backfill: { step: string; title: string; tip: string }[]
}

export const reservationDetail = (name: string) =>
  call<ReservationDetail>("kamra.api.reservation_detail", { reservation: name })

/** The ID scan as a data URL. Served through a role-gated endpoint rather than
 *  its /private/files/ URL: Frappe would authorise that via the Reservation's
 *  doctype perms, which this site's Custom DocPerm rows deny to Front Desk. */
export const idDocumentImage = (reservation: string, row?: string) =>
  call<{ data: string; captured_on: string }>("kamra.api.id_document_image", { reservation, row })

/** A document kept for a stay, and whose it is (kamra.id_documents.documents_on_file). */
export interface StayDocument {
  kind: "id" | "visa" | "address"
  person: string
  /** an occupant's; null for the main guest's */
  row: string | null
  /** kept on this guest's profile; null when kept on the stay */
  guest: string | null
  /** another one once the picture is replaced */
  file: string
}
export const stayDocument = (reservation: string, d: StayDocument): Promise<{ data: string }> =>
  d.guest ? guestFile(d.guest, d.kind) : idDocumentImage(reservation, d.row ?? undefined)

/** What says which document to delete: `file`, the one on the screen, so that another put in its place is not. */
export type KeptDocument = Pick<StayDocument, "kind" | "person"> & Partial<Pick<StayDocument, "row" | "guest">> & {
  reservation?: string
  file?: string | null
}
/** Delete a document for good. The hotel's admin only (kamra.id_documents.admin_only). */
export const removeDocument = (d: KeptDocument) => d.guest
  ? call<{ ok: boolean }>("kamra.guest_documents.remove_guest_file", { guest: d.guest, kind: d.kind, file: d.file })
  : call<{ ok: boolean }>("kamra.id_documents.remove_stay_document", { reservation: d.reservation, row: d.row, file: d.file })

/** Images kept on the guest profile: an optional photo, the ID, the address proof. */
export type GuestFileKind = "photo" | "id" | "address" | "visa"
export const guestFile = (guest: string, kind: GuestFileKind) =>
  call<{ data: string; is_image: boolean }>("kamra.guest_documents.guest_file", { guest, kind })
export const saveGuestFile = (guest: string, kind: GuestFileKind, data: string) =>
  call<{ ok: boolean }>("kamra.guest_documents.save_guest_file", { guest, kind, data })
/** What the desk edits on a guest's profile: notes, VIP, nationality and the ID's data. */
export const saveGuestProfile = (guest: string, values: Record<string, unknown>) =>
  call<{ ok: boolean }>("kamra.guest_documents.save_guest_profile", { guest, values })
export const removeGuestFile = (guest: string, kind: GuestFileKind) =>
  call<{ ok: boolean }>("kamra.guest_documents.remove_guest_file", { guest, kind })

export const verifyPrecheckin = (reservation: string) =>
  call<{ ok: boolean; status: string }>("kamra.api.verify_precheckin", { reservation })

export const developerInfo = () =>
  call<{ user: string; has_key: boolean; base_url: string }>(
    "kamra.api.developer_info",
  )

export const generateApiKey = () =>
  call<{ api_key: string; api_secret: string }>("kamra.api.generate_api_key")

/** What an amendment would do to the bill (amend_stay_preview /
 * room_move_preview). A booking bills the nightly rates confirmed at
 * booking; a change to what is sold re-quotes them, and the server refuses
 * the change unless the new price is confirmed. */
export interface RepricePreview {
  current_amount: number
  new_amount: number
  difference: number
  needs_confirmation: boolean
  nights: { date: string; rate: number; demand_premium_pct: number }[]
  /** a stay in house: what the rate-change policy does to nights already
   * on the folio (kept at their charged rate, or credited by Kamra) */
  charged_nights?: {
    policy: string
    nights: { date: string; charged: number; new: number; action: string }[]
    kept_difference: number
    credit_total: number
  }
  /** new dates: what was paid so far and what is left to pay after them (below 0, in the guest's favour) */
  paid?: number
  new_balance?: number | null
}

/** The price of a check-in before its day (amend_stay_preview, early_arrival=1), and what the stay owes at it:
 * the figures of checkin_flow are the booked dates'. */
export type EarlyArrivalPreview = RepricePreview & {
  owes: { balance_due: number; card_due: number; photo_missing_tax: number | null }
}

export const earlyArrivalPreview = (reservation: string, check_in_date: string, check_out_date: string) =>
  call<EarlyArrivalPreview>("kamra.api.amend_stay_preview", { reservation, check_in_date, check_out_date, early_arrival: 1 })

export const amendStayPreview = (
  reservation: string,
  check_in_date: string,
  check_out_date: string,
  /** the new dates are for the room it has (amend_stay follows): one that is taken is refused before the price.
   *  Not at an early check-in, which may still change the room */
  same_room = false,
) =>
  call<RepricePreview>("kamra.api.amend_stay_preview", {
    reservation,
    check_in_date,
    check_out_date,
    same_room: same_room ? 1 : 0,
  })

export const amendStay = (
  reservation: string,
  check_in_date: string,
  check_out_date: string,
  confirm_price = 0,
) =>
  call<{ nights: number; amount_after_tax: number }>("kamra.api.amend_stay", {
    reservation,
    check_in_date,
    check_out_date,
    confirm_price,
  })

/** Preview the new price, ask the user when it changes, then amend with the
 * price confirmed. Resolves null when the user declines. */
export async function amendStayConfirmed(
  reservation: string,
  check_in_date: string,
  check_out_date: string,
  ask: (p: RepricePreview) => boolean,
) {
  const p = await amendStayPreview(reservation, check_in_date, check_out_date, true)
  if (p.needs_confirmation && !ask(p)) return null
  return amendStay(reservation, check_in_date, check_out_date, p.needs_confirmation ? 1 : 0)
}

export const setLateArrival = (reservation: string, late_arrival: boolean, eta?: string) =>
  call<{ ok: boolean }>("kamra.api.set_late_arrival", {
    reservation,
    late_arrival: late_arrival ? 1 : 0,
    ...(eta !== undefined ? { eta } : {}),
  })

/** Where "Send booking details" goes: the guest's email, or null and the reason the button is off. */
export const bookingSummaryRecipient = (reservation: string) =>
  call<{ email: string | null; reason: string | null }>("kamra.api.booking_summary_recipient", { reservation })

/** Email the guest the booking's details as the drawer shows them now (state, dates, money). */
export const emailBookingSummary = (reservation: string) =>
  call<{ sent_to: string }>("kamra.api.email_booking_summary", { reservation })


// --- who collects a channel booking (HR-380, kamra.channel_payments) ---------------------------

export type PlatformCollector = "Hotel" | "Virtual card" | "OTA"

/** kamra.channel_payments.refund_parts */
export interface RefundParts {
  /** 0: none of it is the card's */
  card: number
  guest: number
}

/** kamra.channel_payments.collection: the reservation drawer's money notice. */
export interface PlatformCollection {
  collector: PlatformCollector
  channel: string | null
  /** YYYY-MM-DD: the first day the hotel can charge it */
  charge_from: string | null
  /** YYYY-MM-DD: the last day the guest cancels free on the channel's policy */
  free_cancel_until: string | null
  state: "ota_paid" | "to_collect" | "collected" | "refund_due" | "settled"
  due: number
  refund: number
  /** `refund` by whose it is, when some of it is the guest's and not the platform's virtual card's */
  refund_parts?: RefundParts | null
  /** the commission the platform kept of the price, whoever pays the rest: its virtual card or, at the hotel, the guest (0: none) */
  card_fee?: number
  /** what the card brings, or the guest pays the hotel, without it */
  card_holds?: number
  /** what goes back to the guest: of a refund, their part; to collect, what they paid by their own card, once the card is charged */
  guest_refund?: number
  /** what of it goes back before the guest leaves, whatever the platform pays: its virtual card did not go through */
  refund_now?: number
  /** the card payments the desk is asked first whether they were the platform's virtual card (D-HR-169) */
  ask?: CardAsk[]
  /** the desk said the virtual card did not go through (HR-557): who and when; `due` is to be claimed from the platform */
  card_declined?: { by: string | null; on: string } | null
  /** with it, in house: what the guest still owes of their own (the tax of their document, the extras), paid at
   *  check-out and never claimed of the platform (HR-557c) */
  guest_owes?: number
  /** the card charged: the guest's own money paid outside Kamra's bills that goes back to them, until the desk records
   *  it was given back (HR-553b): `text` in the currency they paid it in, `by` where, `movement` the record */
  outside_back?: OutsideBack | null
}

export interface OutsideBack {
  amount: number
  text: string
  by: string | null
  movement: string | null
}

/** A card payment taken without the virtual card's mark, asked whose it was (channel_payments.card_asks). */
export interface CardAsk {
  payment: string
  /** a Caja movement outside Kamra's bills, answered there (HR-559) */
  movement?: string
  folio: string
  /** in the property's currency; null for a Caja movement in another currency without its exchange rate yet */
  amount: number | null
  /** then, its amount written in the currency it was taken in (HR-553i): asked all the same */
  text?: string
  /** YYYY-MM-DD: the day it was taken */
  date: string | null
  mode: string
}

/** The desk's answer: the payment was the platform's virtual card (`card`) or the guest's own card. */
export const answerCardPayment = (payment: string, card: boolean) =>
  call<{ reservation: string; card: number; asks: CardAsk[] }>("kamra.channel_payments.answer_card_payment",
    { payment, card: card ? 1 : 0 })

/** «The card did not go through» on a stay that ended (HR-557, D-HR-171): it leaves Today and its page says what
 *  the virtual card owes is to be claimed from the platform; nothing is charged to the guest. `declined` false takes it back. */
export const markCardDeclined = (reservation: string, declined: boolean) =>
  call<{ reservation: string; card_declined: { by: string | null; on: string } | null }>(
    "kamra.channel_payments.mark_card_declined", { reservation, declined: declined ? 1 : 0 })

/** The website's non-refundable rate (NR-2): one Rate Plan of the property, never mapped to a channel.
 *  `offered` is the plan switched on; `discount_pct` the percent off (10 = 10% off); `plan` null until first saved. */
export interface NonRefundableOffer {
  offered: boolean
  discount_pct: number
  plan: string | null
}

export const getNonRefundableOffer = (property: string) =>
  call<NonRefundableOffer>("kamra.non_refundable.get_offer", { property })

export const setNonRefundableOffer = (property: string, offered: boolean, discountPct: number) =>
  call<NonRefundableOffer>("kamra.non_refundable.set_offer",
    { property, offered: offered ? 1 : 0, discount_pct: discountPct })

export type PlatformCollectionState = "refund" | "no_show" | "cancelled" | "in_house" | "left" | "arrival" | "now" | "upcoming" | "unknown" | "ask"

export interface PlatformCollectionRow {
  name: string
  guest_name: string
  channel: string | null
  ota_ref_tail: string | null
  status: string
  collector: PlatformCollector
  check_in_date: string
  nights: number
  charge_from: string | null
  free_cancel_until: string | null
  /** the refund in a "refund" row, what is due in the others; null in an "unknown" one (its bill could not be
   *  read) and in an "ask" one (whose a card payment was is asked on its page first) */
  amount: number | null
  /** the refund's `amount` by whose it is, when some of it is the guest's and not the platform's virtual card's */
  parts?: RefundParts | null
  /** a refund of the guest's own money outside Kamra's bills, the virtual card charged (HR-553b): its text and where */
  /** `left`: what is left there of a stay that costs less now (73C); then no text, `amount` says it */
  outside?: { text: string | null; by: string | null; left?: boolean; card?: boolean } | null
  folio: string | null
  /** what the bill of its group still lacks, on the room that leaves last: no folio, its page collects it */
  group?: boolean
  state: PlatformCollectionState
}

/** kamra.channel_payments.to_collect: the manager's list on Today. */
export interface PlatformCollections {
  count: number
  total: number
  refunds: { count: number; total: number }
  today: string
  rows: PlatformCollectionRow[]
}
