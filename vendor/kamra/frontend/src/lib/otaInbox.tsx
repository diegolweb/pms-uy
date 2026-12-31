import { useCallback, useEffect, useMemo, useRef, useState } from "react"
import { ChatPhoto, ImageMark, type ImageResult } from "../components/ChatImages"
import { shortDate, stayRange, type OtaThread } from "../components/OtaMessagesCard"
import { call, getCurrentProperty } from "./api"
import { tn, useT } from "./i18n"
import { heldFor, inboxId, type Inbox, type InboxBubble, type InboxRow } from "./inbox"
import { serverError } from "./resource"
import { cn } from "./utils"

/* The guest messages of Booking.com, Expedia and Airbnb (through Channex) for the
   Message Center: the reply goes to the guest on their platform. Kamra keeps no
   copy of the messages: they are read live, so only the open conversation is. */

interface Msg {
  id: string
  sender: "guest" | "property" | "system"
  text: string
  at: string | null
  /** image: false only when it is known not to be one */
  attachments: { index: number; image?: boolean }[]
  /** the platform still has its picture in hand */
  pending?: boolean
  /** it never reached the guest: why, in the desk's words */
  failed?: string | null
}
const LIST_EVERY_MS = 30_000
const PENDING_EVERY_MS = 15_000
// what was sent from here is looked at again for a while: a platform can refuse it later
const WATCH_EVERY_MS = 60_000
const WATCH_FOR_MS = 10 * 60_000
interface ThreadsReply {
  app_missing: boolean
  connected: boolean
  is_admin: boolean
  threads: OtaThread[]
}

/** "Triple · 26 al 30 dic": what tells one inquiry from another. */
const roomAndDates = (th: OtaThread) => [
  th.room_type,
  th.check_in && th.check_out ? stayRange(th.check_in, th.check_out) : null,
]

/** "2 adultos, 1 niño", as picked on the platform. */
const party = (th: OtaThread) =>
  [
    th.adults ? tn(th.adults, "{n} adult", "{n} adults") : null,
    th.children ? tn(th.children, "{n} child", "{n} children") : null,
    th.infants ? tn(th.infants, "{n} infant", "{n} infants") : null,
  ]
    .filter(Boolean)
    .join(", ")

/** Joined with dots; a line breaks between two parts, never inside one ("4 / noches"). */
const joined = (parts: (string | null | undefined)[]) =>
  parts.flatMap((p) => (p ? [p.replaceAll(" ", "\u00a0")] : [])).join(" · ")

/** `key`: the open thread, null with none of these open (nothing is read then);
 *  `may`: this user's permission; `onList` goes with every reading of the list. */
export function useOtaInbox(key: string | null, may: boolean, onList: () => void): Inbox {
  const { t } = useT()
  const property = getCurrentProperty()
  const [data, setData] = useState<ThreadsReply | null>(null)
  const [listError, setListError] = useState<string | null>(null)
  const [loaded, setLoaded] = useState<{ key: string; msgs: Msg[] } | null>(null)
  const [failed, setFailed] = useState<{ key: string; error: string } | null>(null)
  // the pictures sent from here, by their message: seen at once, while the platform has them in hand
  const sentImages = useRef<Record<string, string>>({})
  const sentAt = useRef<Record<string, number>>({})
  const openRef = useRef(key)
  openRef.current = key
  const msgs = heldFor(key, loaded)?.msgs ?? []

  const loadList = useCallback(() => {
    if (!may) return
    call<ThreadsReply | null>("kamra.channel_messages.threads", { property })
      .then((d) => {
        setData(d ?? { app_missing: false, connected: false, is_admin: false, threads: [] })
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

  const lastAt = data?.threads.find((th) => th.thread === key)?.last_at
  const loadOpen = useCallback(() => {
    if (!key || !may || openRef.current !== key) return
    call<{ messages: Msg[] }>("kamra.channel_messages.thread", { property, thread: key })
      .then((d) => {
        if (openRef.current !== key) return
        setLoaded({ key, msgs: d.messages })
        setFailed(null)
      })
      .catch((e) => openRef.current === key && setFailed({ key, error: serverError(e) }))
  }, [property, key, may])
  const addMsg = (thread: string, m: Msg) => {
    sentAt.current[thread] = Date.now()
    setLoaded((l) => (l?.key === thread && !l.msgs.some((x) => x.id === m.id) ? { ...l, msgs: [...l.msgs, m] } : l))
  }

  useEffect(() => {
    if (!key) setLoaded(null)
    loadOpen()
  }, [key, loadOpen, lastAt])
  // nothing tells when the platform is done with a picture: it is asked while one is pending
  const pending = msgs.some((m) => m.pending)
  useEffect(() => {
    if (!pending) return
    const id = setInterval(loadOpen, PENDING_EVERY_MS)
    return () => clearInterval(id)
  }, [pending, loadOpen])
  useEffect(() => {
    if (!key) return
    const id = setInterval(() => {
      if (Date.now() - (sentAt.current[key] ?? 0) < WATCH_FOR_MS) loadOpen()
    }, WATCH_EVERY_MS)
    return () => clearInterval(id)
  }, [key, loadOpen])

  const rows = useMemo(
    () =>
      data?.threads.map((th): InboxRow => {
        const asks = joined(roomAndDates(th))
        const nights = th.nights ? tn(th.nights, "{n} night", "{n} nights") : null
        return {
          id: inboxId("ota", th.thread),
          channel: "ota",
          key: th.thread,
          name: th.guest_name,
          provider: th.provider,
          platform: th.platform,
          lastAt: th.last_at,
          unanswered: th.unanswered,
          reservation: th.reservation,
          line: th.inquiry
            ? t("Inquiry, not booked yet")
            : th.check_in && [t("Arrives {date}", { date: shortDate(th.check_in) }), nights].filter(Boolean).join(" · "),
          // no booking yet, so nobody arrives: what they ask for, on its own line
          ask: (th.inquiry && asks) || null,
          preview:
            th.preview &&
            (th.last_sender === "property" ? (
              t("You: {text}", { text: th.preview })
            ) : th.preview === t("Image") ? (
              <ImageMark />
            ) : (
              th.preview
            )),
          header: joined([
            th.inquiry ? t("Inquiry, not booked yet") : null,
            ...roomAndDates(th),
            th.inquiry ? nights : null,
            th.inquiry ? party(th) : null,
          ]),
        }
      }) ?? null,
    [data, t],
  )

  const bubbles = msgs.map((m): InboxBubble => {
    const own = m.attachments.length ? undefined : sentImages.current[m.id]
    const photo = !!own || m.attachments.some((a) => a.image !== false)
    const inset = photo && "max-w-64 px-2"
    return {
      id: m.id,
      side: m.sender,
      at: m.at,
      photo,
      pending: m.pending,
      failed: m.failed,
      body: (
        <>
          {m.text && <p className={cn("break-words whitespace-pre-wrap", inset, photo && "pb-1.5")}>{m.text}</p>}
          {own && <ChatPhoto src={own} gone={null} />}
          {m.attachments.map((a) => {
            const href = `/api/method/kamra.channel_messages.attachment?${new URLSearchParams({
              property: property ?? "",
              thread: key ?? "",
              message: m.id,
              index: String(a.index),
            })}`
            const link = (
              <a
                key={a.index}
                href={href}
                target="_blank"
                rel="noreferrer"
                className={cn(
                  "mt-1 block text-xs font-semibold hover:underline",
                  inset,
                  m.sender === "property" ? "text-white" : "text-brand-700",
                )}
              >
                {t("View attachment")}
              </a>
            )
            if (a.image === false) return link
            return (
              <div key={a.index} className={cn(a !== m.attachments[0] && "mt-1.5")}>
                <ChatPhoto src={href} gone={link} />
              </div>
            )
          })}
        </>
      ),
    }
  })

  return {
    rows,
    listError,
    appMissing: data?.app_missing,
    isAdmin: data?.is_admin,
    bubbles,
    error: heldFor(key, failed)?.error ?? null,
    sessionOpen: null,
    loadList,
    loadOpen,
    async reply(thread, text) {
      addMsg(thread, await call<Msg>("kamra.channel_messages.reply", { property, thread, text }))
      loadList()
    },
    /** One by one, and then the text. */
    async sendImages(thread, chat, draft, sent) {
      await chat.send(inboxId("ota", thread), draft, {
        captions: false,
        image: ({ data, client_id }) =>
          call<ImageResult>("kamra.channel_messages.reply_image", { property, thread, data, client_id }),
        text: async () => {
          const m = await call<Msg>("kamra.channel_messages.reply", { property, thread, text: draft.trim() })
          sent()
          addMsg(thread, m)
        },
        onSent: (id, data) => {
          sentImages.current[id] = data
          addMsg(thread, { id, sender: "property", text: "", at: new Date().toISOString(), attachments: [] })
        },
        onCaptionSent: () => {},
        onUnsure: loadOpen,
      })
      loadList()
    },
    async noReply(thread) {
      await call("kamra.channel_messages.no_reply_needed", { property, thread })
      loadList()
    },
    assistantSent(thread, m) {
      addMsg(thread, { id: m.message_id, sender: "property", text: m.text, at: m.at, attachments: [] })
      loadList()
    },
  }
}
