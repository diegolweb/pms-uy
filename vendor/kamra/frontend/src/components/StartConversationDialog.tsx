import { useEffect, useState } from "react"
import { Loader2 } from "lucide-react"
import { useNavigate } from "react-router-dom"
import { call, getCurrentProperty, serverError } from "../lib/api"
import { t as translate, useUILanguage } from "../lib/i18n"
import { cn } from "../lib/utils"
import { useEscapeLayer } from "../lib/escapeLayer"
import { Button } from "./ui/button"
import { Sheet } from "./ui/sheet"

/* HR-430: the desk writes first. From a booking or a guest's profile, the
   dialog asks the server which channels can reach the guest now (their
   platform, WhatsApp, email), proposes one, and sends. Who it goes to is
   always the server's: the browser sends only the booking or the guest. */

type ChannelKey = "ota" | "whatsapp" | "email"

interface ChannelOption {
  channel: ChannelKey
  available: boolean
  reason: string | null
  provider?: string | null
  platform?: string | null
  thread?: string | null
  number?: string | null
  session_open?: boolean
  via?: "text" | "template" | null
  template_preview?: string | null
  to?: string | null
}

interface ContactOptions {
  reservation: string | null
  guest: string | null
  guest_name: string
  language: string
  suggested: ChannelKey | null
  channels: ChannelOption[]
}

const TEMPLATE_MAX = 900 // the server's MAX_TEXT: the template's {{3}}

function channelLabel(c: ChannelOption): string {
  if (c.channel === "ota")
    return c.platform ? translate("Via {platform}", { platform: c.platform }) : translate("Via the booking's platform")
  if (c.channel === "whatsapp") return translate("WhatsApp")
  return translate("Email")
}

export default function StartConversationDialog(props: {
  reservation?: string
  guest?: string
  open: boolean
  onClose: () => void
}) {
  useUILanguage()
  const property = getCurrentProperty()
  const navigate = useNavigate()
  const [opts, setOpts] = useState<ContactOptions | null>(null)
  const [choice, setChoice] = useState<ChannelKey | null>(null)
  const [text, setText] = useState("")
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [sentTo, setSentTo] = useState<string | null>(null)
  // Escape closes this dialog alone, never the booking (or profile) under it,
  // and not while it holds an unsent message or is sending (Cancel still
  // closes it); once sent («Sent to …»), it closes
  useEscapeLayer(() => {
    if (!busy && (sentTo || !text.trim())) props.onClose()
  }, props.open)

  useEffect(() => {
    if (!props.open) return
    let live = true
    setOpts(null)
    setError(null)
    setSentTo(null)
    setText("")
    call<ContactOptions>("kamra.guest_contact.options", {
      property,
      ...(props.reservation ? { reservation: props.reservation } : { guest: props.guest }),
    })
      .then((o) => {
        if (!live) return
        setOpts(o)
        setChoice(o.suggested)
      })
      .catch((e) => live && setError(serverError(e)))
    return () => {
      live = false
    }
  }, [props.open, property, props.reservation, props.guest])

  if (!props.open) return null

  const chosen = opts?.channels.find((c) => c.channel === choice && c.available) ?? null
  const byTemplate = chosen?.channel === "whatsapp" && chosen.via === "template"
  const oneLine = text.split(/\s+/).filter(Boolean).join(" ")

  async function send() {
    if (!chosen || !opts || !text.trim()) return
    setBusy(true)
    setError(null)
    const who = opts.reservation && props.reservation ? { reservation: opts.reservation } : { guest: opts.guest }
    try {
      if (chosen.channel === "ota") {
        const out = await call<{ thread: string | null }>("kamra.guest_contact.start_ota", {
          property,
          reservation: opts.reservation,
          text,
        })
        props.onClose()
        navigate(out.thread ? `/ota-messages?thread=${encodeURIComponent(out.thread)}` : "/ota-messages")
      } else if (chosen.channel === "whatsapp") {
        const out = await call<{ number: string }>("kamra.guest_contact.start_whatsapp", { property, text, ...who })
        props.onClose()
        navigate(`/whatsapp?number=${encodeURIComponent(out.number)}`)
      } else {
        const out = await call<{ sent_to: string }>("kamra.guest_contact.start_email", { property, text, ...who })
        setSentTo(out.sent_to)
      }
    } catch (e) {
      setError(serverError(e))
    } finally {
      setBusy(false)
    }
  }

  const footer = sentTo ? (
    <div className="flex justify-end">
      <Button onClick={props.onClose}>{translate("Close")}</Button>
    </div>
  ) : (
    <div className="flex justify-end gap-2">
      <Button variant="outline" onClick={props.onClose} disabled={busy}>
        {translate("Cancel")}
      </Button>
      <Button onClick={send} disabled={busy || !chosen || !text.trim()} data-testid="start-conversation-send">
        {busy ? translate("Sending…") : translate("Send")}
      </Button>
    </div>
  )

  return (
    <Sheet
      title={translate("Start a conversation")}
      description={opts?.guest_name || undefined}
      onClose={props.onClose}
      footer={footer}
    >
      <div data-testid="start-conversation">
        {sentTo ? (
          <p className="rounded-lg bg-emerald-50 p-3 text-sm text-emerald-800" role="status">
            {translate("Sent to {to}. The reply will reach your reservations email.", { to: sentTo })}
          </p>
        ) : !opts ? (
          !error && (
            <p className="flex items-center gap-2 text-sm text-zinc-500">
              <Loader2 className="size-4 animate-spin" aria-hidden />
              {translate("Loading…")}
            </p>
          )
        ) : (
          <div className="space-y-4">
            <fieldset className="space-y-2">
              <legend className="mb-1 text-sm font-medium text-zinc-700">{translate("Write by")}</legend>
              {opts.channels.map((c) => (
                <label
                  key={c.channel}
                  className={cn(
                    "flex items-start gap-3 rounded-lg border px-3 py-2.5 text-sm",
                    c.available ? "cursor-pointer border-zinc-200 hover:bg-zinc-50" : "border-zinc-100 opacity-60",
                    choice === c.channel && c.available && "border-brand-600 bg-zinc-50",
                  )}
                >
                  <input
                    type="radio"
                    name="start-conversation-channel"
                    className="mt-0.5"
                    checked={choice === c.channel && c.available}
                    disabled={!c.available}
                    onChange={() => setChoice(c.channel)}
                  />
                  <span className="min-w-0">
                    <span className="block font-medium text-zinc-800">{channelLabel(c)}</span>
                    {c.available ? (
                      (c.to || c.number) && <span className="block text-zinc-500">{c.to || c.number}</span>
                    ) : (
                      c.reason && <span className="block text-zinc-500">{translate(c.reason)}</span>
                    )}
                  </span>
                </label>
              ))}
            </fieldset>

            {chosen && (
              <label className="block">
                <span className="mb-1 block text-sm font-medium text-zinc-700">{translate("Your message")}</span>
                <textarea
                  className="block w-full rounded-lg border border-zinc-300 px-3 py-2 text-sm focus:border-brand-600 focus:outline-none"
                  rows={5}
                  value={text}
                  maxLength={byTemplate ? TEMPLATE_MAX : undefined}
                  onChange={(e) => setText(e.target.value)}
                  data-testid="start-conversation-text"
                />
              </label>
            )}

            {byTemplate && chosen?.template_preview && (
              <div className="rounded-lg bg-zinc-50 p-3 text-sm text-zinc-700">
                <p className="mb-1 font-medium">{translate("It goes with the approved template:")}</p>
                <p className="whitespace-pre-line">{chosen.template_preview.replace("{{3}}", oneLine || "…")}</p>
              </div>
            )}
          </div>
        )}
        {error && (
          <p className="mt-4 rounded-lg bg-rose-50 p-3 text-sm text-rose-700" role="alert">
            {error}
          </p>
        )}
      </div>
    </Sheet>
  )
}
