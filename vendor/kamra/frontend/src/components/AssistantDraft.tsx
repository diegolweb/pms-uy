import { useCallback, useEffect, useRef, useState } from "react"
import { Pause, Pencil, Send, Sparkles, Trash2, Undo2 } from "lucide-react"
import { call, conversationChanges, getCurrentProperty, serverError } from "../lib/api"
import { useAuth } from "../lib/auth"
import { Button } from "./ui/button"
import { cn } from "../lib/utils"
import { useT, t as translate, uiDateLocale } from "../lib/i18n"
import { ChangeCard, ChangeList, useConversationChanges } from "./AssistantChange"

/* The messaging assistant, as the desk sees it in the two inboxes (OTA
   messages and WhatsApp): the draft it proposes (send, edit or discard), the
   strip with its state (pause it, give the conversation back), the changes
   to a booking it proposes (AssistantChange: the one the draft carries goes
   with it or without it), the "AI" mark on what it sent and the "With the
   desk" tag of the list. All of it is for
   the staff only: nothing here changes the text that reaches the guest.
   Server: kamra.assistant_conversations (states, detail, send_draft,
   discard_draft, pause, resume), behind Assistant Conversation/reply_messages. */

export type AssistantChannel = "ota" | "whatsapp"
export type AssistantState = "active" | "paused" | "escalated"
export type AssistantMode = "off" | "draft" | "auto"
export interface AssistantDetail {
  state: AssistantState
  mode: AssistantMode
  state_until: string | null
  escalated_reason: string | null
  escalated_summary: string | null
  /** to_complete: left with a hand-over for missing information; it goes
   *  only once edited (the server refuses it as it came). */
  draft: { draft_id: string; text: string; at: string | null; to_complete?: boolean } | null
  assistant_message_ids: string[]
}
export type AssistantStates = Record<
  string,
  { state: AssistantState; mode: AssistantMode; has_draft: boolean; escalated_reason: string | null }
>

const METHOD = "kamra.assistant_conversations"
const DETAIL_EVERY_MS = 15_000

/** An error already in the desk's words (shown as is, not through serverError). */
class DeskNotice extends Error {}

/** A WhatsApp number as digits only: Meta stores it without the +, the
 *  assistant keeps it in E.164 with it. */
export const digitsOf = (number: string) => number.replace(/\D/g, "")

/** A guest Meta gives no number for (a username) comes as a BSUID, "US.1349…":
 *  the same pattern as is_bsuid in kamra/whatsapp.py. It is kept as it is. */
const BSUID = /^[A-Z]{2}\.(?:ENT\.)?[A-Za-z0-9]+$/
export const isBsuid = (value: string) => BSUID.test(value.trim())

/** How a WhatsApp conversation is compared and goes in ?number=: a number by
 *  its digits, a BSUID as it is. */
export const whatsappKey = (conversation: string) =>
  isBsuid(conversation) ? conversation.trim() : digitsOf(conversation)

/** The conversation key the assistant uses: the thread (OTA); +digits or the
 *  BSUID (WhatsApp). */
export function assistantKey(channel: AssistantChannel, conversation: string): string {
  if (channel !== "whatsapp") return conversation
  return isBsuid(conversation) ? conversation.trim() : `+${digitsOf(conversation)}`
}

function useCanAssistant(): boolean {
  const { allowed } = useAuth()
  return allowed("Assistant Conversation", "reply_messages")
}

/** The states of the property's conversations of one channel; `load` goes
 *  with the inbox's list refresh. Keyed by thread (OTA) or whatsappKey. */
export function useAssistantStates(channel: AssistantChannel): {
  states: AssistantStates
  load: () => void
} {
  const can = useCanAssistant()
  const property = getCurrentProperty()
  const [states, setStates] = useState<AssistantStates>({})
  const load = useCallback(() => {
    if (!can || !property) return
    call<AssistantStates>(`${METHOD}.states`, { property, channel })
      .then((rows) => {
        if (channel === "ota") return setStates(rows ?? {})
        const byDigits: AssistantStates = {}
        for (const [key, row] of Object.entries(rows ?? {})) byDigits[whatsappKey(key)] = row
        setStates(byDigits)
      })
      .catch(() => {
        /* the list stays as it is: the tag is a hint, the inbox works without it */
      })
  }, [can, property, channel])
  return { states, load }
}

/** Whether the desk has this conversation (escalated by the assistant). */
export function withDesk(states: AssistantStates, channel: AssistantChannel, conversation: string): boolean {
  const key = channel === "whatsapp" ? whatsappKey(conversation) : conversation
  return states[key]?.state === "escalated"
}

/** detail of the open conversation (on opening, every 15 s, and reload()
 *  after each action); null without permission, without a conversation, or
 *  for one Kamra does not know (403, no error shown). */
export function useAssistant(
  channel: AssistantChannel,
  conversation: string | null,
): { detail: AssistantDetail | null; reload: () => void } {
  const can = useCanAssistant()
  const property = getCurrentProperty()
  const [detail, setDetail] = useState<AssistantDetail | null>(null)
  const current = useRef(conversation)
  current.current = conversation

  const reload = useCallback(() => {
    if (!can || !property || !conversation) return setDetail(null)
    const asked = conversation
    call<AssistantDetail>(`${METHOD}.detail`, { property, channel, conversation: assistantKey(channel, asked) })
      .then((d) => {
        if (current.current === asked) setDetail(d)
      })
      .catch(() => {
        if (current.current === asked) setDetail(null)
      })
  }, [can, property, channel, conversation])

  useEffect(() => {
    setDetail(null) // never show one conversation's draft on another
    reload()
    const id = setInterval(reload, DETAIL_EVERY_MS)
    return () => clearInterval(id)
  }, [reload])

  return { detail, reload }
}

/** The escalation reason in the desk's words; an unknown one as it is. */
export function reasonLabel(reason: string | null): string {
  switch (reason) {
    case "guest_asked":
      return translate("the guest asked for a person")
    case "topic":
      return translate("a topic for the desk")
    case "unsure":
      return translate("the assistant is not sure")
    case "media":
      return translate("the guest sent a file or a voice note")
    case "upset":
      return translate("the guest is upset")
    case "loop":
      return translate("the conversation is going in circles")
    case "guard":
      return translate("the reply did not pass the checks")
    case "safety":
      return translate("safety")
    case "self_service":
      return translate("a Booking.com request")
    case "missing_info":
      return translate("the assistant is missing information")
    case "other":
      return translate("other reason")
    default:
      return reason ?? ""
  }
}

/** "AI" next to the time of a message the assistant sent. */
export function AiMark({ onBrand = false }: { onBrand?: boolean }) {
  const { t } = useT()
  const label = t("Sent by the AI")
  return (
    <span
      title={label}
      aria-label={label}
      className={cn(
        "inline-block rounded px-1 font-semibold",
        onBrand ? "bg-white/20 text-white" : "bg-brand-50 text-brand-700",
      )}
    >
      {t("AI")}
    </span>
  )
}

/** "With the desk", the tag of the list. */
export function HandoffPill() {
  const { t } = useT()
  return (
    <span className="ml-1.5 inline-block shrink-0 rounded-md bg-amber-50 px-1.5 py-px text-[10px] font-semibold text-amber-800">
      {t("With the desk")}
    </span>
  )
}

/** Equal but for spacing, as the server compares a draft with what is sent. */
const sameText = (a: string, b: string) => a.split(/\s+/).join(" ").trim() === b.split(/\s+/).join(" ").trim()

const timeOf = (iso: string) =>
  new Date(iso).toLocaleTimeString(uiDateLocale(undefined), { hour: "2-digit", minute: "2-digit" })

/** The state strip and, with a draft, the draft panel. onSent: the message
 *  that went out (to draw it or reload the thread). */
export function AssistantPanel({
  channel,
  conversation,
  detail,
  reload,
  canSend,
  onSent,
}: {
  channel: AssistantChannel
  conversation: string
  detail: AssistantDetail
  reload: () => void
  canSend: boolean
  onSent: (m: { message_id: string; text: string; at: string | null }) => void
}) {
  const { t } = useT()
  const property = getCurrentProperty()
  const [editing, setEditing] = useState(false)
  const [text, setText] = useState("")
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)

  const draft = detail.draft
  const draftId = draft?.draft_id ?? null
  // a new draft (or none) closes the editor; the 15 s refresh of the same one keeps it
  useEffect(() => {
    setEditing(false)
    setText("")
  }, [draftId, conversation])
  useEffect(() => setError(null), [conversation])

  const args = { property, channel, conversation: assistantKey(channel, conversation) }
  const changes = useConversationChanges(channel, args.conversation, draftId, detail)

  async function act(fn: () => Promise<void>) {
    setBusy(true)
    setError(null)
    try {
      await fn()
    } catch (e) {
      setError(e instanceof DeskNotice ? e.message : serverError(e))
    } finally {
      setBusy(false)
      reload()
    }
  }

  // the change the draft carries runs as it goes out (409 and nothing sent if
  // it no longer holds); withoutChange sends the text and drops the change
  const sendDraft = (withoutChange = false) =>
    act(async () => {
      if (!draft) return
      const body = (editing ? text : draft.text).trim()
      if (!body) return
      let sent: { message_id: string; text: string; at: string | null }
      try {
        sent = await call<{ message_id: string; text: string; at: string | null }>(`${METHOD}.send_draft`, {
          ...args,
          draft_id: draft.draft_id,
          text: body,
          ...(withoutChange ? { drop_change: 1 } : {}),
        })
      } catch (e) {
        // a 409 because the change the draft carried expired (24 h unsent):
        // nothing went out, and the desk is told so in plain words
        if ((e as { status?: number }).status === 409 && (await changeExpired(draft.draft_id)))
          throw new DeskNotice(t("The change in this draft expired and nothing was sent. Discard the draft or write the reply yourself."))
        throw e
      }
      setEditing(false)
      onSent({ message_id: sent.message_id, text: sent.text, at: sent.at })
    })
  async function changeExpired(draftId: string): Promise<boolean> {
    if (!property) return false
    try {
      const rows = await conversationChanges(property, channel, args.conversation)
      return rows.some((r) => r.draft_id === draftId && r.state === "expired")
    } catch {
      return false
    }
  }
  const discardDraft = () =>
    act(async () => {
      if (!draft) return
      await call(`${METHOD}.discard_draft`, { ...args, draft_id: draft.draft_id })
    })
  const pause = () => act(async () => void (await call(`${METHOD}.pause`, args)))
  const resume = () => act(async () => void (await call(`${METHOD}.resume`, args)))

  const { state, mode } = detail
  // a draft the AI left half-written for missing information: not as it came
  // (what is missing is the hand-over summary, in the strip above)
  const mustComplete = Boolean(draft?.to_complete) && sameText(editing ? text : (draft?.text ?? ""), draft?.text ?? "")
  const blockSend = busy || !canSend || mode === "off" || mustComplete || !(editing ? text : (draft?.text ?? "")).trim()

  // off and active: the assistant is not in this conversation, nothing to pause
  const showStrip = !(mode === "off" && state === "active")
  if (!showStrip && !draft && !changes.cards.length) return null

  return (
    <div className="border-t border-zinc-100">
      {showStrip && (
        <div
          className={cn(
            "flex flex-wrap items-center gap-x-3 gap-y-1.5 px-3 py-2 text-xs",
            state === "escalated" && "bg-amber-50 text-amber-900",
            state === "paused" && "bg-zinc-50 text-zinc-700",
            state === "active" && "bg-brand-50/60 text-brand-700",
          )}
        >
          <span className="flex min-w-0 items-center gap-1.5 font-semibold">
            <Sparkles className="size-3.5 shrink-0" aria-hidden />
            {state === "escalated"
              ? detail.escalated_reason
                ? t("With the desk: {reason}", { reason: reasonLabel(detail.escalated_reason) })
                : t("With the desk")
              : state === "paused"
                ? detail.state_until
                  ? t("AI paused until {time}", { time: timeOf(detail.state_until) })
                  : t("AI paused")
                : mode === "auto"
                  ? t("AI: answers on its own")
                  : t("AI: drafts, you send")}
          </span>
          {state === "active" ? (
            <Button variant="outline" className="ml-auto px-2.5 py-1 text-xs" disabled={busy} onClick={pause}>
              <Pause className="size-3.5" aria-hidden />
              {t("Pause the AI")}
            </Button>
          ) : (
            <Button variant="outline" className="ml-auto px-2.5 py-1 text-xs" disabled={busy} onClick={resume}>
              <Undo2 className="size-3.5" aria-hidden />
              {t("Give it back to the AI")}
            </Button>
          )}
          {state === "escalated" && detail.escalated_summary && (
            <p className="w-full whitespace-pre-wrap text-amber-800">{detail.escalated_summary}</p>
          )}
        </div>
      )}

      <ChangeList cards={changes.cards} onChanged={reload} />

      {draft && (
        <div className="border-t border-brand-100 bg-brand-50/40 p-3">
          <p className="flex items-center gap-1.5 text-xs font-semibold text-brand-700">
            <Sparkles className="size-3.5" aria-hidden />
            {t("AI draft")}
          </p>
          {editing ? (
            <textarea
              className="mt-1.5 h-24 w-full resize-y rounded-xl border border-zinc-300 bg-white px-3 py-2 text-sm focus:outline-2 focus:outline-offset-1 focus:outline-brand-600"
              value={text}
              onChange={(e) => setText(e.target.value)}
              autoFocus
            />
          ) : (
            <p className="mt-1.5 max-h-40 overflow-y-auto whitespace-pre-wrap break-words rounded-xl border border-brand-100 bg-white px-3 py-2 text-sm text-zinc-800">
              {draft.text}
            </p>
          )}
          {mustComplete && (
            <p className="mt-2 text-xs font-medium text-amber-800">
              {t("Complete this draft before sending it: the assistant was missing information.")}
            </p>
          )}
          {changes.attached && (
            <div className="mt-2">
              <ChangeCard change={changes.attached} onChanged={reload} attached />
            </div>
          )}
          <div className="mt-2 flex flex-wrap items-center gap-2">
            <Button disabled={blockSend} onClick={() => sendDraft()}>
              <Send className="size-4" aria-hidden />
              {t("Send")}
            </Button>
            {changes.attached && (
              <Button
                variant="outline"
                className="whitespace-nowrap"
                disabled={blockSend}
                onClick={() => sendDraft(true)}
              >
                {t("Send without the change")}
              </Button>
            )}
            {editing ? (
              <Button variant="outline" disabled={busy} onClick={() => setEditing(false)}>
                {t("Cancel")}
              </Button>
            ) : (
              <Button
                variant="outline"
                disabled={busy}
                onClick={() => {
                  setText(draft.text)
                  setEditing(true)
                }}
              >
                <Pencil className="size-4" aria-hidden />
                {t("Edit")}
              </Button>
            )}
            <Button variant="ghost" disabled={busy} onClick={discardDraft}>
              <Trash2 className="size-4" aria-hidden />
              {t("Discard")}
            </Button>
          </div>
        </div>
      )}

      {error && <p className="px-3 pb-2 text-xs text-rose-600">{translate(error)}</p>}
    </div>
  )
}
