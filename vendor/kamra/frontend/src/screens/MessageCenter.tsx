import { useEffect, useMemo, useRef, useState } from "react"
import { MessagesSquare, Send } from "lucide-react"
import { Link, useLocation, useNavigate, useSearchParams } from "react-router-dom"
import { useAuth } from "../lib/auth"
import { inboxId, type InboxRow } from "../lib/inbox"
import { useOtaInbox } from "../lib/otaInbox"
import { useReplyDrafts } from "../lib/replyDrafts"
import { serverError } from "../lib/resource"
import { reservationPath } from "../lib/routing"
import { pageHeld } from "../lib/pageHold"
import { onMessagesChanged, refreshUnanswered } from "../lib/unansweredMessages"
import { useWhatsAppInbox } from "../lib/whatsappInbox"
import { Button } from "../components/ui/button"
import { cn } from "../lib/utils"
import { useT, t as translate, tn } from "../lib/i18n"
import { PlatformPill, UnansweredDot, whenLabel } from "../components/OtaMessagesCard"
import {
  AiMark,
  AssistantPanel,
  HandoffPill,
  useAssistant,
  useAssistantStates,
  whatsappKey,
  withDesk,
} from "../components/AssistantDraft"
import { Hint, ReactionsOn } from "../components/MessageReactions"
import { ImageButton, ImageTray, StoppedMark, TOUCH, sendLabel, useChatImages, useKeepLastInSight } from "../components/ChatImages"

/* The desk's one inbox: what guests write on WhatsApp, Booking.com, Expedia and
   Airbnb, in one list, the open conversation beside it, and the reply on the same
   channel. Each channel reads and sends on its own (lib/otaInbox, lib/whatsappInbox)
   and one that fails leaves the others as they are. A conversation goes by its `id`,
   channel and all: what is written, its pictures and every send belong to it. */

const PATH = "/messages"
const CHANNELS = ["WhatsApp", "BookingCom", "Expedia", "AirBNB"]
const FILTERS = ["unanswered", "all"] as const
type Filter = (typeof FILTERS)[number]

/** The conversation of an address: ?thread= (the platforms) or ?number= (WhatsApp, by
 *  its digits: Meta stores it without the +; a BSUID as it is). */
function idIn(params: URLSearchParams): string | null {
  const thread = params.get("thread")
  if (thread) return inboxId("ota", thread)
  const number = whatsappKey(params.get("number") ?? "")
  return number ? inboxId("whatsapp", number) : null
}

const newestFirst = (a: InboxRow, b: InboxRow) => {
  const [x, y] = [a.lastAt ?? "", b.lastAt ?? ""]
  return x === y ? 0 : x < y ? 1 : -1
}

const chip = (on: boolean) =>
  cn(
    "rounded-full border px-3 py-1 text-sm transition",
    on
      ? "border-brand-600 bg-brand-600 font-semibold text-white"
      : "border-zinc-200 bg-white text-zinc-600 hover:bg-zinc-50",
  )

export default function MessageCenter() {
  const { t } = useT()
  const { allowed } = useAuth()
  const mayOta = allowed("Channel Message Thread", "reply_messages")
  const mayWhatsApp = allowed("WhatsApp Message", "reply_messages")

  // the bell and older links still say /ota-messages and /whatsapp. The three are this
  // same screen, so that one of them never takes away what is being written
  const { pathname, search } = useLocation()
  const navigate = useNavigate()
  useEffect(() => {
    if (pathname !== PATH) navigate({ pathname: PATH, search }, { replace: true })
  }, [pathname, search, navigate])

  const [params, setParams] = useSearchParams()
  const linked = idIn(params)
  const wanted = linked && (linked.startsWith("ota:") ? mayOta : mayWhatsApp) ? linked : null
  const [active, setActive] = useState<string | null>(wanted)
  const channel = active?.startsWith("whatsapp:") ? "whatsapp" : "ota"
  const key = active && active.slice(channel.length + 1)

  const { states: otaStates, load: loadOtaStates } = useAssistantStates("ota")
  const { states: whatsAppStates, load: loadWhatsAppStates } = useAssistantStates("whatsapp")
  const ota = useOtaInbox(channel === "ota" ? key : null, mayOta, loadOtaStates)
  const whatsApp = useWhatsAppInbox(channel === "whatsapp" ? key : null, mayWhatsApp, loadWhatsAppStates)
  const inbox = channel === "ota" ? ota : whatsApp
  const assistant = useAssistant(channel, key)
  const aiIds = new Set(assistant.detail?.assistant_message_ids ?? [])

  const rows = useMemo(
    () => [...(ota.rows ?? []), ...(whatsApp.rows ?? [])].sort(newestFirst),
    [ota.rows, whatsApp.rows],
  )
  // every list this user may read has come, or its error
  const ready =
    (mayOta || mayWhatsApp) &&
    (!mayOta || !!ota.rows || !!ota.listError) &&
    (!mayWhatsApp || !!whatsApp.rows || !!whatsApp.listError)

  // the menu's number and this screen's are the same: they are read again together
  const { loadList: loadOta } = ota
  const { loadList: loadWhatsApp } = whatsApp
  useEffect(
    () =>
      onMessagesChanged(() => {
        loadOta()
        loadWhatsApp()
      }),
    [loadOta, loadWhatsApp],
  )
  useEffect(() => {
    if (ready) refreshUnanswered()
  }, [ready, ota.rows, whatsApp.rows])

  // null until the lists are here: the ones waiting if there are any, else all
  const [filter, setFilter] = useState<Filter | null>(null)
  const [only, setOnly] = useState<string | null>(null)
  const channels = useMemo(() => {
    const place = (provider: string) => (CHANNELS.indexOf(provider) + 1 || CHANNELS.length + 1)
    return [...new Map(rows.map((r) => [r.provider, r.platform]))].sort(([a], [b]) => place(a) - place(b))
  }, [rows])
  const provider = channels.length > 1 && channels.some(([p]) => p === only) ? only : null
  const ofChannel = provider ? rows.filter((r) => r.provider === provider) : rows
  const unanswered = ofChannel.filter((r) => r.unanswered)
  const tab = filter ?? (!ready || rows.some((r) => r.unanswered) ? "unanswered" : "all")
  const shown = tab === "unanswered" ? unanswered : ofChannel
  const activeRow = rows.find((r) => r.id === active)

  const { draft, setDraft, sent: draftSent } = useReplyDrafts(active)
  const [busy, setBusy] = useState(false)
  const sending = useRef(false) // two quick presses are one reply
  // an error belongs to the conversation it was for, and waits for it: its text is still there
  const [failed, setFailed] = useState<{ id: string; error: string } | null>(null)
  const error = failed && failed.id === active ? failed.error : inbox.error
  const boxRef = useRef<HTMLTextAreaElement>(null)
  const bottomRef = useRef<HTMLDivElement>(null)
  const pastSession = channel === "whatsapp" && inbox.sessionOpen === false
  const chat = useChatImages(
    active,
    boxRef,
    pastSession
      ? t("More than 24 hours have passed since their last message: WhatsApp does not let you send images.")
      : null,
  )
  const { bubbles } = inbox

  // the address (the bell, a reservation, a link) opens its conversation, also with
  // another one open; one newer than the list asks for it again
  const followed = useRef<string | null>(null)
  const settling = useRef<string | null>(null)
  useEffect(() => {
    if (!wanted || wanted === followed.current) return
    followed.current = settling.current = wanted
    setActive(wanted)
    setFailed((f) => (f?.id === wanted ? f : null))
    const its = wanted.startsWith("ota:") ? ota : whatsApp
    if (its.rows && !its.rows.some((r) => r.id === wanted)) its.loadList()
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [wanted])
  // and it is in sight in the list, once: already answered, or on another channel than the chosen one
  useEffect(() => {
    const row = rows.find((r) => r.id === settling.current)
    if (!row) return
    settling.current = null
    if (!row.unanswered) setFilter("all")
    setOnly((p) => (p === row.provider ? p : null))
  }, [rows, wanted])

  // with none in the address, the first one of what is shown opens; a refresh never changes it
  const first = shown[0]?.id
  useEffect(() => {
    if (!ready) return
    setFilter((f) => f ?? tab)
    if (first) setActive((a) => a ?? first)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [ready, first])

  useEffect(() => {
    if (pageHeld()) return // under an open booking the conversation stays where it was
    bottomRef.current?.scrollIntoView({ behavior: "smooth" })
  }, [bubbles.length])
  useKeepLastInSight(chat, bottomRef)

  function open(row: InboxRow) {
    const to = new URLSearchParams(row.channel === "ota" ? { thread: row.key } : { number: whatsappKey(row.key) })
    followed.current = idIn(to)
    settling.current = null
    setActive(row.id)
    setFailed((f) => (f?.id === row.id ? f : null))
    setParams(to, { replace: true })
  }

  /** One send at a time, to the conversation open now, whatever is open when it ends. */
  async function act(id: string, fn: () => Promise<void>) {
    sending.current = true
    setBusy(true)
    setFailed(null)
    try {
      await fn()
      assistant.reload() // the server paused the assistant and dropped its draft
    } catch (e) {
      setFailed({ id, error: serverError(e) })
    } finally {
      sending.current = false
      setBusy(false)
    }
  }

  async function sendReply() {
    if (!active || !key || sending.current || chat.sending) return
    const sent = () => draftSent(active, draft)
    if (chat.images.length) {
      setFailed(null) // the text that did not go is in this send too: the tray says what stops it
      await inbox.sendImages(key, chat, draft, sent)
      return assistant.reload()
    }
    if (!draft.trim()) return
    chat.hush()
    await act(active, async () => {
      await inbox.reply(key, draft.trim())
      sent()
    })
  }

  async function markNoReply() {
    if (active && key && !sending.current) await act(active, () => inbox.noReply(key))
  }

  async function react(id: string, emoji: string) {
    if (!active || !key || !inbox.react) return
    setFailed((f) => (f?.id === active ? null : f))
    try {
      await inbox.react(key, id, emoji)
    } catch (e) {
      setFailed({ id: active, error: serverError(e) })
    }
  }

  const lists = [
    { name: "WhatsApp", error: whatsApp.listError },
    { name: "Booking.com, Expedia, Airbnb", error: ota.listError },
  ]
  const whole = ready && !lists.some((l) => l.error) // nothing is missing: an empty list is empty

  return (
    <div className="space-y-4">
      <header>
        <h1 className="text-xl font-semibold tracking-tight">{t("Message Center")}</h1>
        <p className="mt-1 text-sm text-zinc-500">
          {t("Everything guests write on WhatsApp, Booking.com, Expedia and Airbnb. What you answer here reaches them on the same channel.")}
        </p>
      </header>

      {ota.appMissing && ota.isAdmin && (
        <div className="rounded-2xl border border-amber-200 bg-amber-50 p-5 text-sm text-amber-900">
          {t("Platform messages are not enabled in Channex.")}
        </div>
      )}
      {lists.map(
        (l) =>
          l.error && (
            <p key={l.name} className="text-sm text-rose-600">
              {l.name}: {translate(l.error)}
            </p>
          ),
      )}

      {rows.length === 0 && !active && (whole || !(mayOta || mayWhatsApp)) ? (
        <div className="rounded-2xl border border-dashed border-zinc-300 p-10 text-center">
          <MessagesSquare className="mx-auto size-8 text-zinc-300" aria-hidden />
          <p className="mt-3 text-sm text-zinc-600">{t("No conversations yet")}</p>
        </div>
      ) : (
        <>
          <div className="flex flex-wrap items-center gap-2">
            {FILTERS.map((f) => (
              <button key={f} aria-pressed={tab === f} onClick={() => setFilter(f)} className={chip(tab === f)}>
                {f === "unanswered" ? t("Unanswered ({n})", { n: unanswered.length }) : t("All conversations")}
              </button>
            ))}
            {/* narrower on a phone: the four in one line */}
            {channels.length > 1 && (
              <div className="flex w-full flex-wrap gap-1.5 sm:gap-2 lg:ms-1 lg:w-auto lg:border-s lg:border-zinc-200 lg:ps-3">
                {channels.map(([p, name]) => (
                  <button
                    key={p}
                    aria-pressed={provider === p}
                    onClick={() => setOnly(provider === p ? null : p)}
                    className={cn(chip(provider === p), "max-sm:px-2.5")}
                  >
                    {name}
                  </button>
                ))}
              </div>
            )}
          </div>

          {/* min-w-0: a long message is cut in its row instead of widening the page */}
          <div className="grid gap-4 lg:grid-cols-3">
            <div className="min-w-0 rounded-2xl border border-zinc-200 bg-white">
              {whole && shown.length === 0 ? (
                <p className="p-6 text-center text-sm text-zinc-500">{t("No unanswered messages.")}</p>
              ) : (
                <ul className="max-h-[70vh] divide-y divide-zinc-100 overflow-y-auto">
                  {shown.map((row) => (
                    <li key={row.id}>
                      <button
                        onClick={() => open(row)}
                        className={cn(
                          "w-full px-4 py-3 text-left transition hover:bg-zinc-50",
                          active === row.id && "bg-brand-50",
                        )}
                      >
                        <div className="flex items-baseline justify-between gap-2">
                          <span className="flex min-w-0 items-center text-sm font-semibold text-zinc-800">
                            {row.unanswered && <UnansweredDot />}
                            <span className="truncate">{row.name}</span>
                            {withDesk(row.channel === "ota" ? otaStates : whatsAppStates, row.channel, row.key) && <HandoffPill />}
                          </span>
                          <span className="shrink-0 text-[11px] text-zinc-400">{whenLabel(row.lastAt)}</span>
                        </div>
                        <p className="mt-0.5 text-[11px] text-zinc-500">
                          <PlatformPill provider={row.provider} platform={row.platform} />
                          {row.line}
                        </p>
                        {row.ask && <p className="mt-0.5 text-xs font-medium text-zinc-700">{row.ask}</p>}
                        {row.preview && <p className="mt-0.5 truncate text-xs text-zinc-600">{row.preview}</p>}
                        {chat.stuck(row.id) && <StoppedMark />}
                      </button>
                    </li>
                  ))}
                </ul>
              )}
            </div>

            <div className="flex max-h-[70vh] min-h-[24rem] min-w-0 flex-col rounded-2xl border border-zinc-200 bg-white lg:col-span-2">
              {activeRow && (
                <div className="flex items-center gap-3 border-b border-zinc-100 px-4 py-3">
                  <div className="min-w-0 break-words">
                    <p className="font-semibold text-zinc-800">{activeRow.name}</p>
                    <p className="text-xs text-zinc-500">
                      <PlatformPill provider={activeRow.provider} platform={activeRow.platform} />
                      {activeRow.header}
                    </p>
                  </div>
                  {activeRow.reservation && (
                    <Link
                      to={reservationPath(activeRow.reservation)}
                      className="ml-auto shrink-0 text-xs font-semibold text-brand-700 hover:underline"
                    >
                      {t("Open the booking →")}
                    </Link>
                  )}
                </div>
              )}
              <div className="flex-1 space-y-2 overflow-y-auto bg-zinc-50/60 p-4">
                {bubbles.map((m) => {
                  const inset = m.photo && "max-w-64 px-2"
                  const ours = m.side === "property"
                  if (m.quiet)
                    return (
                      <p key={m.id} className={cn("px-2 text-xs text-zinc-500", ours && "text-right")}>
                        {[ours && t("Hotel"), m.body, whenLabel(m.at)].filter(Boolean).join(" · ")}
                      </p>
                    )
                  return (
                    <ReactionsOn
                      key={m.id}
                      ours={ours}
                      guest={activeRow?.name ?? t("Guest")}
                      reactions={m.reactions ?? []}
                      onReact={m.reactable ? (emoji) => react(m.id, emoji) : undefined}
                      className={cn("max-w-[75%] text-sm", m.photo && "w-fit", ours && "ml-auto", m.side === "system" && "mx-auto")}
                    >
                      <div
                        className={cn(
                          "rounded-2xl",
                          m.photo ? "p-1.5" : "px-3.5 py-2",
                          ours && "rounded-br-md bg-brand-600 text-white",
                          m.side === "guest" && "rounded-bl-md border border-zinc-200 bg-white text-zinc-800",
                          m.side === "system" && "bg-zinc-100 text-center text-xs text-zinc-500",
                        )}
                      >
                        {m.body}
                        {m.pending && <p className={cn("mt-1 text-xs", inset)}>{t("Processing the image…")}</p>}
                        {m.failed && (
                          <p className={cn("mt-1 text-xs break-words", inset, ours ? "text-rose-100" : "text-rose-700")}>
                            {m.failed}
                          </p>
                        )}
                        <p className={cn("mt-1 text-[10px]", inset, ours ? "text-brand-100" : "text-zinc-400")}>
                          {ours && `${t("Hotel")} · `}
                          {ours && aiIds.has(m.id) && (
                            <>
                              <AiMark onBrand /> ·{" "}
                            </>
                          )}
                          {[whenLabel(m.at), m.status].filter(Boolean).join(" · ")}
                          {m.edited && " · "}
                          {m.edited &&
                            (m.edited.before.length ? (
                              <Hint
                                end={ours}
                                label={`${m.edited.label}. ${t("It said before:")} ${m.edited.before.join(" / ")}`}
                                hint={`${t("It said before:")}\n${m.edited.before.join("\n")}`}
                                className="relative underline decoration-dotted underline-offset-2 after:absolute after:-inset-2"
                              >
                                {m.edited.label}
                              </Hint>
                            ) : (
                              m.edited.label
                            ))}
                        </p>
                      </div>
                    </ReactionsOn>
                  )
                })}
                <div ref={bottomRef} />
              </div>
              {activeRow && active && key && assistant.detail && (
                <AssistantPanel
                  key={active}
                  channel={channel}
                  conversation={key}
                  detail={assistant.detail}
                  reload={() => {
                    assistant.reload()
                    if (channel === "ota") loadOtaStates()
                    else loadWhatsAppStates()
                  }}
                  canSend={!pastSession}
                  onSent={(m) => inbox.assistantSent(key, m)}
                  onNoReply={inbox.loadList}
                />
              )}
              {error && <p className="border-t border-zinc-100 px-3 pt-3 text-sm text-rose-600">{translate(error)}</p>}
              {activeRow && (
                <div className={cn("p-3", !error && "border-t border-zinc-100")}>
                  {pastSession && (
                    <p className="mb-2 text-xs text-amber-700">
                      {t("No guest message in the last 24 hours - WhatsApp only delivers templates outside the session window. A guest writing to you reopens it.")}
                    </p>
                  )}
                  {/* Meta gives no trace of a picture back: the conversation here would not show it */}
                  <ImageTray
                    chat={chat}
                    onSend={sendReply}
                    unsure={
                      channel === "whatsapp"
                        ? t("We do not know if it arrived: look at it on the hotel's phone before sending it again.")
                        : t("We do not know if it arrived: check the conversation before sending it again.")
                    }
                  />
                  <textarea
                    key={active}
                    ref={boxRef}
                    className="h-14 w-full resize-none rounded-xl border border-zinc-300 bg-white px-3 py-2 text-sm focus:outline-2 focus:outline-offset-1 focus:outline-brand-600"
                    placeholder={t("Write your reply…")}
                    value={draft}
                    onChange={(e) => setDraft(e.target.value)}
                    onKeyDown={(e) => e.key === "Enter" && (e.ctrlKey || e.metaKey) && sendReply()}
                  />
                  {channel === "ota" && chat.images.length > 0 && draft.trim() && (
                    <p className="mt-1 text-xs text-zinc-600">
                      {tn(
                        chat.images.length,
                        "On {platform} they arrive separately: first the image, then the text.",
                        "On {platform} they arrive separately: first the {n} images, then the text.",
                        { platform: activeRow.platform },
                      )}
                    </p>
                  )}
                  <div className="mt-2 flex flex-wrap items-center gap-2">
                    <Button
                      className={TOUCH}
                      disabled={busy || !!chat.sending || chat.unsure || !(draft.trim() || chat.images.length)}
                      onClick={sendReply}
                    >
                      <Send className="size-4" aria-hidden />
                      {sendLabel(chat)}
                    </Button>
                    <ImageButton chat={chat} />
                    <Button
                      variant="outline"
                      className={TOUCH}
                      disabled={busy || !!chat.sending || !activeRow.unanswered}
                      onClick={markNoReply}
                    >
                      {t("No reply needed")}
                    </Button>
                    {!chat.closed && (
                      <span className="ml-auto hidden text-[11px] text-zinc-500 lg:inline">
                        {t("You can also paste an image with Ctrl+V")}
                      </span>
                    )}
                  </div>
                </div>
              )}
            </div>
          </div>
        </>
      )}
    </div>
  )
}
