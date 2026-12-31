import { useEffect, useReducer, useRef, useState, type ReactNode, type RefObject } from "react"
import { Image as ImageIcon, Loader2, X } from "lucide-react"
import { serverError } from "../lib/api"
import { toChatImage } from "../lib/chatImages"
import { t as translate, useT } from "../lib/i18n"
import { cn } from "../lib/utils"
import { Button } from "./ui/button"
import DocumentImage from "./DocumentImage"

/* The pictures of the two inboxes (WhatsApp and the platforms): the ones chosen
   or pasted for a guest, waiting over the text until «Send», and the ones in the
   conversation. They belong to the conversation they were chosen in, like what is
   being written in it (lib/replyDrafts): opening another never carries them along,
   and once on their way they, their text and any retry go to that one only. */

const MOST = 5
const ACCEPT = "image/jpeg,image/png,image/webp,image/gif" // no HEIC: an iPhone then hands over a JPG
const CAPTION_MOST = 1024 // WhatsApp's
const BUSY_EVERY_MS = 3000
const BUSY_TIMES = 5

export type ImageResult = { sent: true; id: string } | { sent: false; busy?: boolean; unsure?: boolean }

interface TrayImage {
  key: string
  /** the server sends one number once: the same on a retry, another only when the desk says so */
  clientId: string
  /** null while the browser makes it ready */
  data: string | null
  ready: Promise<void>
  state: "idle" | "waiting" | "sending" | "failed" | "unsure"
  error: string | null
  /** what goes under it, kept while a first try may have got through with it */
  caption: string | null
}
interface Tray {
  images: TrayImage[]
  notice: string | null
  sending: { n: number; total: number } | null
}

/** How one inbox sends to the conversation it was pressed in. */
export interface ImageSender {
  image: (image: { data: string; client_id: string; caption: string }) => Promise<ImageResult>
  text: () => Promise<void>
  /** the text goes under the first picture (WhatsApp), not after them all */
  captions: boolean
  onSent: (id: string, data: string) => void
  /** the text went out under a picture */
  onCaptionSent: () => void
  /** it may have gone out: the conversation says */
  onUnsure: () => void
}

const pause = (ms: number) => new Promise((done) => setTimeout(done, ms))

export function useChatImages(conversation: string | null, box: RefObject<HTMLElement | null>, closed: string | null = null) {
  // a ref, not state: a send reads it again after every wait
  const trays = useRef<Record<string, Tray>>({})
  const [, draw] = useReducer((n: number) => n + 1, 0)
  const trayOf = (id: string) => (trays.current[id] ??= { images: [], notice: null, sending: null })
  const tray = conversation ? trayOf(conversation) : null

  function add(files: File[]) {
    if (!conversation || !files.length) return
    const to = trayOf(conversation)
    to.notice = closed
    if (closed) return draw()
    const room = Math.max(0, MOST - to.images.length)
    if (files.length > room) to.notice = translate("5 images at a time at most.")
    for (const file of files.slice(0, room)) {
      const image: TrayImage = {
        key: crypto.randomUUID(), clientId: crypto.randomUUID(), data: null, ready: Promise.resolve(),
        state: "idle", error: null, caption: null,
      }
      image.ready = toChatImage(file)
        .then((data) => void (image.data = data))
        .catch(() => {
          to.images = to.images.filter((i) => i !== image)
          to.notice = translate("This browser cannot open this photo. Save it as JPG and choose it again.")
        })
        .then(draw)
      to.images.push(image)
    }
    draw()
  }

  function remove(image: TrayImage) {
    if (!tray || image.state === "waiting" || image.state === "sending") return
    tray.images = tray.images.filter((i) => i !== image)
    tray.notice = null
    draw()
  }

  /** The ones waiting in `id`, one by one and in order, and `text` with them; it stops at the first that fails. */
  async function send(id: string, text: string, by: ImageSender) {
    const from = trayOf(id)
    if (from.sending || from.images.some((i) => i.state === "unsure")) return
    const batch = [...from.images]
    from.notice = null
    from.sending = { n: 1, total: batch.length }
    for (const image of batch) Object.assign(image, { state: "waiting", error: null })
    let left = text.trim()
    try {
      for (const [at, image] of batch.entries()) {
        from.sending = { n: at + 1, total: batch.length }
        image.state = "sending"
        draw()
        await image.ready
        if (!image.data) return // it could not be opened, and the desk is told so
        image.caption ??= by.captions && at === 0 && [...left].length <= CAPTION_MOST ? left : ""
        const sent = { data: image.data, client_id: image.clientId, caption: image.caption }
        let result: ImageResult
        try {
          result = await by.image(sent) // the network cut: lib/api asks once more, with the same number
          for (let i = 0; !result.sent && result.busy && i < BUSY_TIMES; i++) {
            await pause(BUSY_EVERY_MS)
            result = await by.image(sent)
          }
        } catch (e) {
          image.state = "failed"
          image.error = serverError(e)
          const { status = 0 } = e as { status?: number }
          if (status >= 400 && status < 500) image.caption = null // refused: nothing went out
          return
        }
        if (!result.sent) {
          image.state = "unsure"
          by.onUnsure()
          return
        }
        from.images = from.images.filter((i) => i !== image)
        by.onSent(result.id, image.data)
        if (left && image.caption === left) {
          left = ""
          by.onCaptionSent()
        }
      }
      if (left) {
        draw()
        try {
          await by.text()
        } catch (e) {
          from.notice = serverError(e)
        }
      }
    } finally {
      for (const image of batch) if (image.state === "waiting" || image.state === "sending") image.state = "idle"
      from.sending = null
      draw()
    }
  }

  // Ctrl+V anywhere with a conversation open, but not in another field, nor under a window
  const paste = useRef<(e: ClipboardEvent) => void>(() => {})
  paste.current = (e) => {
    const at = e.target instanceof Element ? e.target : null
    if (!conversation || e.defaultPrevented || !e.clipboardData) return
    if (at !== box.current && at?.closest("input, textarea, select, [contenteditable]")) return
    if (document.querySelector('[aria-modal="true"]')) return
    if (e.clipboardData.types.includes("text/plain")) return // Word and Excel bring both: the text is what is wanted
    const files = [...e.clipboardData.files].filter((f) => f.type.startsWith("image/"))
    if (!files.length) return
    e.preventDefault()
    add(files)
  }
  useEffect(() => {
    const on = (e: ClipboardEvent) => paste.current(e)
    document.addEventListener("paste", on)
    return () => document.removeEventListener("paste", on)
  }, [])

  return {
    images: tray?.images ?? [],
    notice: tray?.notice ?? null,
    sending: tray?.sending ?? null,
    /** one that may have gone out waits for the desk to say: nothing else goes until then */
    unsure: tray?.images.some((i) => i.state === "unsure") ?? false,
    closed,
    add,
    remove,
    send,
    /** one of `id` did not go, or it is not known, and the desk may be looking at another conversation */
    stuck: (id: string) => !!trays.current[id]?.images.some((i) => i.state === "failed" || i.state === "unsure"),
    /** a new number: the server takes it as another picture */
    renew: (image: TrayImage) => Object.assign(image, { clientId: crypto.randomUUID(), state: "idle", caption: null }),
    hush: () => {
      if (tray?.notice) {
        tray.notice = null
        draw()
      }
    },
  }
}
export type ChatImages = ReturnType<typeof useChatImages>

/** The tray takes room from the conversation: its last messages stay in sight. */
export function useKeepLastInSight(chat: ChatImages, bottom: RefObject<HTMLElement | null>) {
  const shape = chat.images.length ? (chat.images.find((i) => i.error || i.state === "unsure")?.state ?? "tray") : ""
  useEffect(() => {
    if (shape) bottom.current?.scrollIntoView({ block: "nearest" })
  }, [shape, bottom])
}

/** 44 px to the finger on a phone. */
export const TOUCH = "min-h-11 sm:min-h-0"

export function ImageButton({ chat, disabled }: { chat: ChatImages; disabled?: boolean }) {
  const { t } = useT()
  const input = useRef<HTMLInputElement>(null)
  return (
    <>
      <input
        ref={input}
        type="file"
        multiple
        accept={ACCEPT}
        className="hidden"
        onChange={(e) => {
          chat.add([...(e.target.files ?? [])])
          e.target.value = "" // the same one can be chosen again
        }}
      />
      <Button
        type="button"
        variant="outline"
        className={TOUCH}
        disabled={disabled || !!chat.closed || !!chat.sending}
        title={chat.closed ?? undefined}
        onClick={() => input.current?.click()}
      >
        <ImageIcon className="size-4" aria-hidden />
        {t("Image")}
      </Button>
    </>
  )
}

/** What the «Send» button says: how many have gone, while they go. */
export function sendLabel(chat: ChatImages): string {
  if (!chat.sending) return translate("Send")
  return chat.images.some((i) => i.state === "sending")
    ? translate("Sending {n} of {total}…", chat.sending)
    : translate("Sending…")
}

/** The pictures waiting to go, over the text; `onSend`, the inbox's own «Send»; `unsure`,
 *  where to look for one that may have gone out. */
export function ImageTray({ chat, onSend, unsure }: { chat: ChatImages; onSend: () => void; unsure: string }) {
  const { t } = useT()
  const stopped = chat.images.find((i) => i.state === "failed" || i.state === "unsure")
  if (!chat.images.length && !chat.notice) return null
  return (
    <div className="mb-2">
      {chat.images.length > 0 && (
        <ul className="flex flex-wrap gap-3 pt-2">
          {chat.images.map((image) => {
            const going = image.state === "waiting" || image.state === "sending"
            return (
              <li key={image.key} className="relative">
                {image.data ? (
                  <img
                    src={image.data}
                    alt={t("Image")}
                    className={cn(
                      "size-20 rounded-xl border border-zinc-200 bg-white object-cover",
                      image === stopped && "outline-2 outline-rose-600",
                    )}
                  />
                ) : (
                  <span className="flex size-20 items-center justify-center rounded-xl border border-zinc-200 bg-zinc-50">
                    <Loader2 className="size-5 animate-spin text-zinc-400" aria-hidden />
                  </span>
                )}
                {going ? (
                  <span className="absolute inset-0 flex items-center justify-center rounded-xl bg-black/55 text-[11px] font-semibold text-white">
                    {image.state === "sending" ? t("Sending…") : t("Waiting")}
                  </span>
                ) : (
                  <button
                    type="button"
                    aria-label={t("Remove the image")}
                    title={t("Remove the image")}
                    onClick={() => chat.remove(image)}
                    className="group absolute -end-5 -top-5 flex size-11 items-center justify-center rounded-full focus-visible:outline-2 focus-visible:-outline-offset-4 focus-visible:outline-brand-600"
                  >
                    <span className="flex size-6 items-center justify-center rounded-full border-2 border-white bg-zinc-900 text-white group-hover:bg-zinc-700">
                      <X className="size-3.5" aria-hidden />
                    </span>
                  </button>
                )}
              </li>
            )
          })}
        </ul>
      )}
      {stopped && (
        <div role="alert" className="mt-2 text-xs">
          <p className="text-rose-700">
            {stopped.state === "unsure" ? unsure : stopped.error}
          </p>
          <div className="mt-1.5 flex flex-wrap gap-2">
            <Button
              type="button"
              variant="outline"
              className={cn("text-xs", TOUCH)}
              onClick={() => {
                if (stopped.state === "unsure") chat.renew(stopped)
                onSend()
              }}
            >
              {stopped.state === "unsure" ? t("Send it again") : t("Retry")}
            </Button>
            <Button type="button" variant="outline" className={cn("text-xs", TOUCH)} onClick={() => chat.remove(stopped)}>
              {t("Take off")}
            </Button>
          </div>
        </div>
      )}
      {chat.notice && (
        <p role="alert" className="mt-2 text-xs text-rose-700">
          {chat.notice}
        </p>
      )}
    </div>
  )
}

/** A picture of the conversation: small, and in large on a press; `gone` where it cannot be shown. */
export function ChatPhoto({ src, gone }: { src: string | null; gone: ReactNode }) {
  const { t } = useT()
  const [failed, setFailed] = useState<string | null>(null)
  if (!src || failed === src) return gone
  return (
    <DocumentImage
      src={src}
      alt={t("Image")}
      loading="lazy"
      onError={() => setFailed(src)}
      // its size is known before it comes: the conversation does not jump
      className="h-48 w-64 max-w-full rounded-xl bg-zinc-100 object-cover"
    />
  )
}

/** In the list of conversations, for one with a picture that stopped: its tray says why. */
export function StoppedMark() {
  const { t } = useT()
  return <p className="mt-0.5 text-xs font-semibold text-rose-700">{t("Needs attention")}</p>
}

/** «Image» in the list of conversations, for one that ends in a picture. */
export function ImageMark({ caption }: { caption?: string }) {
  const { t } = useT()
  return (
    <>
      <ImageIcon className="me-1 inline size-3.5 align-text-bottom" aria-hidden />
      {caption || t("Image")}
    </>
  )
}
