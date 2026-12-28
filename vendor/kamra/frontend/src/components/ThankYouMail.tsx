/*  The thank-you after the check-out (85B): an hour after the guest leaves, once
    per stay (kamra_uy.notifications.gracias). Direct bookings get an email with
    the Google review and the voucher; Booking.com, Expedia and Airbnb a message
    in the platform's own chat, with neither the voucher nor the hotel's contact
    details; Despegar nothing. What each channel may do comes from the server.

    - the default export: the settings card, on top of Vouchers (configs.ts), the
      Hotel Admin's only;
    - ThankYouLine: what became of it, on the booking once the guest left. */
import { useEffect, useState } from "react"

import { call, getCurrentProperty } from "../lib/api"
import { useAuth } from "../lib/auth"
import { serverError } from "../lib/resource"
import { shownStamp } from "../lib/shownDates"
import { t as translate, useUILanguage } from "../lib/i18n"
import { Button } from "./ui/button"

const API = "kamra_uy.notifications.gracias"
const DIRECT = "Directas"
const NONE = "No enviar"

type Channel = { channel: string; via: string; vias: string[]; review_url: string }
type Settings = {
  enabled: number
  enabled_since: string | null
  voucher_code: string
  vouchers: string[]
  voucher_ok: boolean
  voucher_limits: boolean
  suggestions_email: string
  channels: Channel[]
}

const inputCls =
  "w-full rounded-lg border border-zinc-300 bg-white px-3 py-1.5 text-sm " +
  "focus:outline-2 focus:outline-offset-1 focus:outline-brand-600 " +
  "disabled:bg-zinc-50 disabled:text-zinc-400"

const ADMIN = ["Hotel Admin", "System Manager", "Administrator"]

const viaLabel = (via: string) =>
  via === "Correo" ? translate("Email") : via === "Chat" ? translate("The platform's chat") : translate("Do not send")
const channelLabel = (channel: string) => (channel === DIRECT ? translate("Direct bookings") : channel)

export default function ThankYouMail() {
  const { user, roles } = useAuth()
  return user === "Administrator" || roles.some((r) => ADMIN.includes(r)) ? <SettingsCard /> : null
}

function SettingsCard() {
  useUILanguage()
  const property = getCurrentProperty()
  const [form, setForm] = useState<Settings | null>(null)
  const [saved, setSaved] = useState<Settings | null>(null)
  const [busy, setBusy] = useState(false)
  const [state, setState] = useState<{ ok: boolean; text: string } | null>(null)
  const [test, setTest] = useState({ channel: DIRECT, language: "es", email: "" })

  useEffect(() => {
    let live = true
    setState(null)
    call<Settings>(`${API}.ajustes`, { property })
      .then((s) => {
        if (!live) return
        setForm(s)
        setSaved(s)
      })
      .catch((e) => live && setState({ ok: false, text: serverError(e) }))
    return () => {
      live = false
    }
  }, [property])

  if (!form) {
    return state ? <p className="mb-4 text-sm font-medium text-rose-600">{translate(state.text)}</p> : null
  }

  const dirty = JSON.stringify(form) !== JSON.stringify(saved)
  const edit = (patch: Partial<Settings>) => {
    setState(null)
    setForm({ ...form, ...patch })
  }
  const editChannel = (channel: string, patch: Partial<Channel>) =>
    edit({ channels: form.channels.map((c) => (c.channel === channel ? { ...c, ...patch } : c)) })

  async function run(fn: () => Promise<string>) {
    setBusy(true)
    setState(null)
    try {
      setState({ ok: true, text: await fn() })
    } catch (e) {
      setState({ ok: false, text: translate(serverError(e)) })
    } finally {
      setBusy(false)
    }
  }

  const save = () =>
    run(async () => {
      const s = await call<Settings>(`${API}.guarda_ajustes`, {
        property,
        enabled: form.enabled,
        voucher_code: form.voucher_code,
        suggestions_email: form.suggestions_email,
        channels: JSON.stringify(form.channels.map(({ channel, via, review_url }) => ({ channel, via, review_url }))),
      })
      setForm(s)
      setSaved(s)
      return translate("Settings Saved Successfully")
    })

  const sendTest = () =>
    run(async () => {
      const r = await call<{ sent_to: string }>(`${API}.prueba`, { property, ...test })
      return translate("Test sent to {email}.", { email: r.sent_to })
    })

  const vouchers = form.voucher_code && !form.vouchers.includes(form.voucher_code)
    ? [form.voucher_code, ...form.vouchers]
    : form.vouchers
  const direct = form.channels.find((c) => c.channel === DIRECT)

  return (
    <section className="mb-4 space-y-4 rounded-lg border border-zinc-200 p-4">
      <div>
        <label className="flex items-center gap-2 text-sm font-medium text-zinc-700">
          <input
            type="checkbox"
            className="size-4 rounded accent-brand-600"
            disabled={busy}
            checked={!!form.enabled}
            onChange={(e) => edit({ enabled: e.target.checked ? 1 : 0 })}
          />
          {translate("Thank the guest after the check-out")}
        </label>
        <p className="mt-1 text-xs text-zinc-500">
          {translate(
            "One hour after the check-out, once per stay. It asks for a review and, for direct bookings only, gives the voucher.",
          )}{" "}
          {!!saved?.enabled && saved.enabled_since &&
            translate("On since {time}: earlier check-outs get nothing.", { time: shownStamp(saved.enabled_since) })}
        </p>
      </div>

      <div className="grid gap-3 sm:grid-cols-2">
        <label className="block">
          <span className="mb-1 block text-sm font-medium text-zinc-600">{translate("Voucher for direct bookings")}</span>
          <select className={inputCls} disabled={busy} value={form.voucher_code}
            onChange={(e) => edit({ voucher_code: e.target.value })}>
            <option value="">{translate("No voucher")}</option>
            {vouchers.map((v) => <option key={v} value={v}>{v}</option>)}
          </select>
        </label>
        <label className="block">
          <span className="mb-1 block text-sm font-medium text-zinc-600">{translate("Email for suggestions")}</span>
          <input type="email" className={inputCls} disabled={busy} value={form.suggestions_email}
            onChange={(e) => edit({ suggestions_email: e.target.value })} />
        </label>
      </div>
      {saved?.voucher_code && saved.voucher_code === form.voucher_code && (!saved.voucher_ok ? (
        <p className="text-xs font-medium text-amber-700">
          {translate("The voucher {code} does not exist, is not a percentage or cannot be used today: the email goes out without it.",
            { code: saved.voucher_code })}
        </p>
      ) : saved.voucher_limits && (
        <p className="text-xs font-medium text-amber-700">
          {translate("The voucher {code} has a date, a minimum of nights or a maximum of uses, and the email does not say so.",
            { code: saved.voucher_code })}
        </p>
      ))}

      <div className="space-y-3">
        {form.channels.map((c) => (
          <div key={c.channel} className="grid items-center gap-2 border-t border-zinc-100 pt-3 sm:grid-cols-[9rem_12rem_1fr]">
            <span className="text-sm font-medium text-zinc-700">{channelLabel(c.channel)}</span>
            {c.vias.length > 1 ? (
              <select className={inputCls} disabled={busy} value={c.via}
                aria-label={translate("How it is sent: {channel}", { channel: channelLabel(c.channel) })}
                onChange={(e) => editChannel(c.channel, { via: e.target.value })}>
                {c.vias.map((v) => <option key={v} value={v}>{viaLabel(v)}</option>)}
              </select>
            ) : (
              <span className="text-sm text-zinc-500">{viaLabel(NONE)}</span>
            )}
            {c.vias.length > 1 ? (
              <input type="url" className={inputCls} disabled={busy || c.via === NONE} value={c.review_url}
                placeholder={translate("No link: the message goes out without it")}
                aria-label={translate("Review link: {channel}", { channel: channelLabel(c.channel) })}
                onChange={(e) => editChannel(c.channel, { review_url: e.target.value })} />
            ) : (
              <span className="text-xs text-zinc-500">{translate("Its contract does not allow writing to the guest.")}</span>
            )}
          </div>
        ))}
        {direct?.via !== NONE && !direct?.review_url && (
          <p className="text-xs font-medium text-amber-700">
            {translate("The Google review link is missing: the email asks for the review without a button.")}
          </p>
        )}
      </div>

      <div className="flex flex-wrap items-center gap-3">
        <Button disabled={busy || !dirty} onClick={save}>{busy ? translate("Saving…") : translate("Save")}</Button>
        {state && (
          <span role={state.ok ? "status" : "alert"}
            className={`text-sm font-medium ${state.ok ? "text-emerald-600" : "text-rose-600"}`}>{state.text}</span>
        )}
      </div>

      <div className="space-y-2 border-t border-zinc-200 pt-4">
        <p className="text-sm font-medium text-zinc-700">{translate("Send me a test")}</p>
        <div className="grid gap-2 sm:grid-cols-[12rem_9rem_1fr_auto]">
          <select className={inputCls} disabled={busy} value={test.channel} aria-label={translate("Channel")}
            onChange={(e) => setTest({ ...test, channel: e.target.value })}>
            {form.channels.filter((c) => c.vias.length > 1).map((c) =>
              <option key={c.channel} value={c.channel}>{channelLabel(c.channel)}</option>)}
          </select>
          <select className={inputCls} disabled={busy} value={test.language} aria-label={translate("Language")}
            onChange={(e) => setTest({ ...test, language: e.target.value })}>
            <option value="es">Español</option>
            <option value="pt">Português</option>
            <option value="en">English</option>
          </select>
          <input type="email" className={inputCls} disabled={busy} value={test.email} placeholder={translate("Email")}
            aria-label={translate("Email")} onChange={(e) => setTest({ ...test, email: e.target.value })} />
          <Button variant="outline" disabled={busy || dirty || !test.email.trim()} onClick={sendTest}>
            {translate("Send test")}
          </Button>
        </div>
        <p className="text-xs text-zinc-500">
          {translate("It works with the thank-you off, and no guest gets anything. Save your changes first.")}
        </p>
      </div>
    </section>
  )
}

type Status = {
  state: "sent" | "due" | "waiting" | "no"
  at?: string
  via?: "correo" | "chat"
  voucher?: boolean
  reason?: string
  ref?: string | null
}

function statusText(s: Status): string {
  if (s.state === "sent") {
    const time = { time: shownStamp(s.at) }
    if (s.via === "chat") return translate("Sent by the platform's chat on {time}", time)
    return s.voucher ? translate("Sent on {time}, with the voucher", time) : translate("Sent on {time}, without a voucher", time)
  }
  if (s.state === "due") return translate("Goes out at {time}", { time: shownStamp(s.at) })
  const ref = { ref: s.ref ?? "" }
  switch (s.reason) {
    case "alojado": return translate("Waiting: the guest is still in {ref}", ref)
    case "sin_contestar": return s.state === "waiting"
      ? translate("Waiting: the guest has a message without an answer")
      : translate("Not sent: the guest had a message without an answer")
    case "repetida": return translate("Not sent: the guest already got it with {ref}", ref)
    case "sin_correo": return translate("Not sent: no email address of the guest's own")
    case "correo_no_valido": return translate("Not sent: the email address is not valid")
    case "no_enviar": return translate("Not sent: this channel does not get it")
    case "fallo_correo": return translate("Not sent: the email could not be delivered")
    case "fallo_chat":
    case "sin_chat": return translate("Not sent: the platform's chat did not accept it")
    default: return translate("Not sent")
  }
}

/** On the booking, once the guest left: nothing while it loads, when it is off or when they left before it was on. */
export function ThankYouLine({ reservation }: { reservation: string }) {
  useUILanguage()
  const [status, setStatus] = useState<Status | null>(null)
  useEffect(() => {
    let live = true
    setStatus(null)
    call<Status | null>(`${API}.estado`, { reservation })
      .then((s) => live && setStatus(s ?? null))
      .catch(() => {}) // a side note of the booking: the booking itself says what failed to load
    return () => {
      live = false
    }
  }, [reservation])
  if (!status) return null
  return (
    <p className="mt-3 text-xs text-zinc-500">
      <span className="font-medium text-zinc-600">{translate("Thank-you message")}:</span> {statusText(status)}
    </p>
  )
}
