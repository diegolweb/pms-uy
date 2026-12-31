import { useCallback, useEffect, useMemo, useRef, useState } from "react"
import { Mic } from "lucide-react"
import { whatsappKey } from "../components/AssistantDraft"
import { ChatPhoto, ImageMark, type ImageResult } from "../components/ChatImages"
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
  last_direction: "Inbound" | "Outbound"
  last_status: string
  last_at: string
  unanswered: boolean
}
interface Msg {
  name: string
  direction: "Inbound" | "Outbound"
  message_type: "Text" | "Template" | "Audio" | "Image" | "Document" | "Location" | "Video" | "Other"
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
}
const LIST_EVERY_MS = 15_000
const OPEN_EVERY_MS = 10_000

/** A photo's caption: without one, Kamra keeps Meta's word for its type. */
const captionOf = (content: string) => (content === "image" || content === "sticker" ? "" : content)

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
    call<{ messages: Msg[]; session_open: boolean } | null>("kamra.whatsapp.thread", { property, number })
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

  const rows = useMemo(
    () =>
      threads &&
      [...byKey].map(([k, th]): InboxRow => {
        const caption = captionOf(th.last_message)
        const words =
          th.last_type === "Image" ? caption || t("Image") : th.last_type === "Audio" ? t("Voice note") : th.last_message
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
          preview:
            th.last_direction === "Outbound" ? (
              t("You: {text}", { text: words })
            ) : th.last_type === "Image" ? (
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
    return {
      id: m.name,
      side: outbound ? "property" : "guest",
      at: m.creation,
      photo: m.message_type === "Image" && !!m.media,
      status: outbound ? translate(m.status) : undefined,
      failed: m.status === "Failed" && m.error ? translate(m.error) : null,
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
            <p className="break-words whitespace-pre-wrap">{m.content}</p>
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
