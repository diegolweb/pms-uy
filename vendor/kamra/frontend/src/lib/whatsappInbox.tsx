import { useCallback, useEffect, useMemo, useRef, useState } from "react"
import { Ban, Mic } from "lucide-react"
import { whatsappKey } from "../components/AssistantDraft"
import { ChatPhoto, ImageMark, type ImageResult } from "../components/ChatImages"
import type { Reaction } from "../components/MessageReactions"
import { call, getCurrentProperty } from "./api"
import { t as translate, useT } from "./i18n"
import { heldFor, inboxId, type Inbox, type InboxBubble, type InboxRow } from "./inbox"
import { serverError } from "./resource"
import { cn } from "./utils"

/* The property's own WhatsApp number for the Message Center: replies go into the
   guest's 24-hour session window. Modeled on Frappe CRM's WhatsApp tab. */

interface Thread {
  number: string
  guest: string | null
  guest_name: string
  reservation: string | null
  last_message: string
  last_type?: Msg["message_type"]
  last_deleted?: boolean
  /** what the last reaction is to; null, not in the conversation here */
  last_target?: { type: Msg["message_type"]; content: string } | null
  last_direction: "Inbound" | "Outbound"
  last_status: string
  last_at: string
  unanswered: boolean
}
interface Msg {
  name: string
  direction: "Inbound" | "Outbound"
  message_type: "Text" | "Template" | "Audio" | "Image" | "Document" | "Location" | "Video" | "Other"
    | "Reaction" | "Edit" | "Deleted" // of a message that is not here
  template_name: string | null
  content: string
  status: string
  error: string | null
  creation: string
  reservation: string | null
  /** Meta still keeps the file (an id, under 7 days); the id itself stays on the server */
  media?: boolean
  /** set with the id since HR-391: an older voice note has neither */
  media_mime?: string | null
  transcript?: string | null
  reactions?: Reaction[]
  /** Meta did not deliver the hotel's last reaction: why */
  reaction_error?: string | null
  /** WhatsApp takes a reaction to it, with the 24 hours open */
  reactable?: boolean
  edited_at?: string | null
  before?: string[]
  edit_lost?: boolean
  deleted?: boolean
}
const LIST_EVERY_MS = 15_000
const OPEN_EVERY_MS = 10_000

/** A photo's caption: without one, Kamra keeps Meta's word for its type. */
const captionOf = (content: string) => (content === "image" || content === "sticker" ? "" : content)

/** A message in words: its own, or what it is. Never Meta's word for its type. */
function inWords(type: Msg["message_type"] | undefined, content: string): string {
  if (type === "Audio") return translate("Voice note")
  if (type === "Image") return content === "sticker" ? translate("Sticker") : captionOf(content) || translate("Image")
  if (type === "Video" && content === "video") return translate("Video")
  if (type === "Document" && content === "document") return translate("Attached document")
  if (type === "Location" && content === "location") return translate("Location")
  if (type !== "Other" || !content || content === "[erased]") return content
  switch (content) {
    case "reaction":
      return translate("Reacted to a message")
    case "edit":
      return translate("Edited a message; the new text was not saved")
    case "revoke":
      return translate("Deleted a message")
    case "contacts":
      return translate("Shared a contact")
    case "order":
      return translate("Sent an order from the catalog")
    case "button":
    case "interactive":
      return translate("Answered with a button")
    case "system":
      return translate("WhatsApp notice")
    default:
      return translate("A message that can only be seen on the hotel's phone")
  }
}

/** What happened to a message that is not in the conversation here, or null for a message. */
function happened(m: Msg): string | null {
  if (m.message_type === "Reaction") return translate("Reacted with {emoji} to an earlier message", { emoji: m.content })
  if (m.message_type === "Deleted") return translate("Deleted an earlier message")
  if (m.message_type === "Edit" && !m.content) return inWords("Other", "edit")
  return m.message_type === "Other" && ["reaction", "edit", "revoke"].includes(m.content) ? inWords("Other", m.content) : null
}

const deletedBy = (direction: Msg["direction"]) =>
  direction === "Outbound" ? translate("Deleted by the hotel") : translate("The guest deleted this message")

const CLIP = 28 // short: the quotes of what a reaction is to close before the row is cut
const clip = (text: string) =>
  text.length > CLIP ? `${text.slice(0, CLIP).replace(/\s+\S*$/, "")}…` : text

/** `key`: the open conversation (whatsappKey), null with none of these open
 *  (nothing is read then); `may`: this user's permission; `onList` goes with
 *  every reading of the list. */
export function useWhatsAppInbox(key: string | null, may: boolean, onList: () => void): Inbox {
  const { t } = useT()
  const property = getCurrentProperty()
  const [threads, setThreads] = useState<Thread[] | null>(null)
  const [listError, setListError] = useState<string | null>(null)
  const [read, setRead] = useState<{ key: string; messages: Msg[]; session_open: boolean } | null>(null)
  const [failed, setFailed] = useState<{ key: string; error: string } | null>(null)
  const openRef = useRef(key)
  openRef.current = key
  const shown = heldFor(key, read)

  const loadList = useCallback(() => {
    if (!may) return
    call<Thread[] | null>("kamra.whatsapp.threads", { property })
      .then((d) => {
        setThreads(d ?? [])
        setListError(null)
      })
      .catch((e) => setListError(serverError(e)))
    onList()
  }, [property, may, onList])

  useEffect(() => {
    if (!may) return
    loadList()
    const id = setInterval(loadList, LIST_EVERY_MS)
    return () => clearInterval(id)
  }, [may, loadList])

  /** Each conversation by its key, with the number as the server writes it. A phone the hotel
   *  typed with spaces or dashes stays apart from its digits, as in the server's list, and a
   *  message to one never puts it in the place of the other, open on the screen. */
  const byKey = useMemo(() => {
    const plain = (th: Thread) => whatsappKey(th.number) === th.number.replace("+", "")
    const all = new Map<string, Thread>()
    for (const th of [...(threads ?? [])].sort((a, b) => Number(plain(b)) - Number(plain(a)) || (a.number < b.number ? -1 : 1)))
      all.set(all.has(whatsappKey(th.number)) ? th.number : whatsappKey(th.number), th)
    return all
  }, [threads])
  const numberOf = (k: string) => byKey.get(k)?.number ?? k

  const number = key && numberOf(key)
  const loadOpen = useCallback(() => {
    if (!key || !may || openRef.current !== key) return
    return call<{ messages: Msg[]; session_open: boolean } | null>("kamra.whatsapp.thread", { property, number })
      .then((d) => {
        if (openRef.current !== key) return
        if (d) setRead({ key, ...d })
        setFailed(null)
      })
      .catch((e) => openRef.current === key && setFailed({ key, error: serverError(e) }))
  }, [property, key, number, may])

  useEffect(() => {
    if (!key) return setRead(null)
    loadOpen()
    const id = setInterval(loadOpen, OPEN_EVERY_MS)
    return () => clearInterval(id)
  }, [key, loadOpen])

  // the hotel's reactions on their way, by message: what the screen shows until the server says the same
  const [reacting, setReacting] = useState<Record<string, string>>({})
  const queue = useRef<Promise<unknown>>(Promise.resolve()) // one by one: the last press is the one that stays
  const lastPress = useRef<Record<string, number>>({})
  const openNow = useRef(loadOpen)
  openNow.current = loadOpen

  const rows = useMemo(
    () =>
      threads &&
      [...byKey].map(([k, th]): InboxRow => {
        const caption = captionOf(th.last_message)
        const words =
          th.last_type === "Reaction"
            ? th.last_target
              ? t("{emoji} to “{text}”", {
                  emoji: th.last_message,
                  text: clip(inWords(th.last_target.type, th.last_target.content)),
                })
              : t("Reacted with {emoji} to an earlier message", { emoji: th.last_message })
            : th.last_type === "Edit" && !th.last_message
              ? inWords("Other", "edit")
              : inWords(th.last_type, th.last_message)
        return {
          id: inboxId("whatsapp", k),
          channel: "whatsapp",
          key: k,
          name: th.guest_name,
          provider: "WhatsApp",
          platform: "WhatsApp",
          lastAt: th.last_at,
          unanswered: th.unanswered,
          reservation: th.reservation,
          line: null,
          ask: null,
          preview: th.last_deleted ? (
            deletedBy(th.last_direction)
          ) : th.last_direction === "Outbound" ? (
            t("You: {text}", { text: words })
          ) : th.last_type === "Image" && th.last_message !== "sticker" ? (
            <ImageMark caption={caption} />
          ) : (
            words
          ),
          header: th.number,
        }
      }),
    [threads, byKey, t],
  )

  const bubbles = (shown?.messages ?? []).map((m): InboxBubble => {
    const href = `/api/method/kamra.whatsapp.media_file?${new URLSearchParams({ property: property ?? "", message: m.name })}`
    const outbound = m.direction === "Outbound"
    const base = { id: m.name, side: outbound ? ("property" as const) : ("guest" as const), at: m.creation, photo: false }
    const line = happened(m)
    if (line) return { ...base, quiet: true, body: line }
    if (m.deleted)
      return {
        ...base,
        body: (
          <p className={cn("flex items-start gap-1.5 italic", outbound ? "text-brand-100" : "text-zinc-500")}>
            <Ban className="mt-0.5 size-3.5 shrink-0" aria-hidden />
            {deletedBy(m.direction)}
          </p>
        ),
      }
    const mine = reacting[m.name]
    const reactions = (m.reactions ?? []).filter((r) => mine === undefined || r.by === "guest")
    return {
      ...base,
      photo: m.message_type === "Image" && !!m.media,
      status: outbound ? translate(m.status) : undefined,
      failed: m.status === "Failed" && m.error ? translate(m.error) : m.reaction_error ? translate(m.reaction_error) : null,
      reactions: mine ? [...reactions, { by: "property", emoji: mine }] : reactions,
      reactable: !!m.reactable && !!shown?.session_open,
      edited: m.edited_at
        ? {
            before: (m.before ?? []).map((text) => inWords(m.message_type, text)),
            label: m.edit_lost ? t("Edited; the new text was not saved") : t("Edited"),
          }
        : undefined,
      body: (
        <>
          {m.message_type === "Template" && (
            <p
              className={cn(
                "mb-0.5 text-[10px] font-semibold uppercase tracking-wide",
                outbound ? "text-brand-100" : "text-zinc-400",
              )}
            >
              {translate("template · ")}
              {m.template_name}
            </p>
          )}
          {m.message_type === "Audio" ? (
            <VoiceNote message={m} href={href} />
          ) : m.message_type === "Image" ? (
            <Photo message={m} href={href} />
          ) : (
            <p className="break-words whitespace-pre-wrap">{inWords(m.message_type, m.content)}</p>
          )}
        </>
      ),
    }
  })

  return {
    rows,
    listError,
    bubbles,
    error: heldFor(key, failed)?.error ?? null,
    sessionOpen: shown?.session_open ?? null,
    loadList,
    loadOpen,
    async reply(to, text) {
      await call("kamra.whatsapp.reply", { property, number: numberOf(to), text })
      loadOpen()
      loadList()
    },
    /** One by one, the text under the first. */
    async sendImages(to, chat, draft, sent) {
      const number = numberOf(to)
      await chat.send(inboxId("whatsapp", to), draft, {
        captions: true,
        image: ({ data, client_id, caption }) =>
          call<ImageResult>("kamra.whatsapp.reply_image", { property, number, data, client_id, caption }),
        text: async () => {
          await call("kamra.whatsapp.reply", { property, number, text: draft.trim() })
          sent()
        },
        onSent: loadOpen,
        onCaptionSent: sent,
        onUnsure: loadOpen,
      })
      loadOpen()
      loadList()
    },
    async react(to, message, emoji) {
      const press = (lastPress.current[message] ?? 0) + 1
      lastPress.current[message] = press
      setReacting((r) => ({ ...r, [message]: emoji }))
      const number = numberOf(to)
      const sent = queue.current.then(() => call("kamra.whatsapp.react", { property, number, message, emoji }))
      queue.current = sent.catch(() => {})
      try {
        await sent
        await openNow.current()
      } finally {
        if (lastPress.current[message] === press)
          setReacting((r) => Object.fromEntries(Object.entries(r).filter(([name]) => name !== message)))
      }
      loadList()
    },
    async noReply(to) {
      await call("kamra.whatsapp.no_reply_needed", { property, number: numberOf(to) })
      loadList()
    },
    assistantSent() {
      loadOpen()
      loadList()
    },
  }
}

/** A photo, small and in large on a press, with its caption under it. */
function Photo({ message: m, href }: { message: Msg; href: string }) {
  const { t } = useT()
  const caption = captionOf(m.content)
  return (
    <>
      <ChatPhoto
        src={m.media ? href : null}
        gone={
          <p className={cn("text-xs", m.media && "max-w-64 px-2 pt-0.5", m.direction === "Outbound" ? "text-brand-100" : "text-zinc-500")}>
            {t("The image is no longer on WhatsApp: open it on the phone.")}
          </p>
        }
      />
      {caption && <p className={cn("mt-1.5 break-words whitespace-pre-wrap", m.media && "max-w-64 px-2")}>{caption}</p>}
    </>
  )
}

/** A guest's voice note: it plays from the inbox while Meta keeps it (7 days),
 *  fetched only when pressed; past that, where to hear it. A note saved before
 *  HR-391 has no file to fetch: just its label. The transcript goes below. */
function VoiceNote({ message: m, href }: { message: Msg; href: string }) {
  const { t } = useT()
  const [failed, setFailed] = useState(false)
  const outbound = m.direction === "Outbound"
  const note = cn("mt-1 text-xs", outbound ? "text-brand-100" : "text-zinc-500")
  return (
    <div className="min-w-0">
      <p className="flex items-center gap-1.5 font-medium">
        <Mic className="size-3.5 shrink-0" aria-hidden />
        {t("Voice note")}
      </p>
      {m.media && !failed ? (
        <audio
          controls
          preload="none"
          src={href}
          onError={() => setFailed(true)}
          aria-label={t("Play the voice note")}
          className="mt-1.5 block h-10 w-64 max-w-full"
        />
      ) : m.media || m.media_mime ? (
        <p className={note}>
          {failed
            ? t("The audio could not be loaded: listen to it on the phone.")
            : t("The audio is no longer on WhatsApp: listen to it on the phone.")}
        </p>
      ) : null}
      {m.transcript && (
        <p className={cn("mt-1.5 whitespace-pre-wrap", outbound ? "text-brand-50" : "text-zinc-700")}>
          <span className={cn("font-medium", outbound ? "text-brand-100" : "text-zinc-500")}>
            {t("Transcript:")}
          </span>{" "}
          {m.transcript}
        </p>
      )}
    </div>
  )
}
