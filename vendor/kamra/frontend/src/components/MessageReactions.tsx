import { useEffect, useLayoutEffect, useRef, useState, type KeyboardEvent, type PointerEvent, type ReactNode } from "react"
import { createPortal } from "react-dom"
import { Plus, SmilePlus } from "lucide-react"
import { EMOJIS, QUICK, sameEmoji, type EmojiGroup } from "../lib/emojis"
import { t as translate, useT } from "../lib/i18n"
import { cn } from "../lib/utils"

/* The reactions of a message, as WhatsApp has them: on the lower edge of its bubble,
   the guest's and the hotel's. With a mouse or the keyboard the face beside the bubble
   opens the six of always and «+»; on a phone, holding the bubble does, under it, so
   that the phone's own menu to copy the text stays free. */

export interface Reaction {
  by: "guest" | "property"
  emoji: string
}

const HOLD_MS = 450
const GAP = 6
const EDGE = 8

/** Beside its anchor and inside the window, over whatever scrolls or cuts. */
function Floating({ anchor, below, end, className, children, ...rest }: {
  anchor: HTMLElement
  below?: boolean
  end?: boolean
  className?: string
  children: ReactNode
  role: string
  "aria-label"?: string
  onKeyDown?: (e: KeyboardEvent<HTMLDivElement>) => void
}) {
  const box = useRef<HTMLDivElement>(null)
  const [at, setAt] = useState<{ left: number; top: number } | null>(null)
  useLayoutEffect(() => {
    const el = box.current
    if (!el) return
    function place() {
      const a = anchor.getBoundingClientRect()
      const { offsetWidth: w, offsetHeight: h } = el!
      const over = a.top - h - GAP
      const under = a.bottom + GAP
      const fitsOver = over >= EDGE
      const fitsUnder = under + h <= innerHeight - EDGE
      const top = (below ? fitsUnder || !fitsOver : fitsUnder && !fitsOver) ? under : over
      const left = end ? a.right - w : a.left
      setAt({
        left: Math.max(EDGE, Math.min(left, innerWidth - w - EDGE)),
        top: Math.max(EDGE, Math.min(top, innerHeight - h - EDGE)),
      })
    }
    place()
    const size = new ResizeObserver(place)
    size.observe(el)
    addEventListener("scroll", place, true)
    addEventListener("resize", place)
    return () => {
      size.disconnect()
      removeEventListener("scroll", place, true)
      removeEventListener("resize", place)
    }
  }, [anchor, below, end])
  const stop = (e: { stopPropagation: () => void }) => e.stopPropagation() // React takes them to the bubble it came from
  return createPortal(
    <div
      ref={box}
      data-floating=""
      className={cn("fixed z-50 print:hidden", !at && "opacity-0", className)}
      style={at ?? { left: 0, top: 0 }}
      onPointerDown={stop}
      onClick={stop}
      {...rest}
    >
      {children}
    </div>,
    document.body,
  )
}

/** A press anywhere else, or Escape, closes what is open. */
function useLeave(open: boolean, anchor: () => HTMLElement | null, close: () => void) {
  const now = useRef({ anchor, close })
  now.current = { anchor, close }
  useEffect(() => {
    if (!open) return
    const press = (e: globalThis.PointerEvent) => {
      const el = e.target as Element
      if (!el.closest?.("[data-floating]") && !now.current.anchor()?.contains(el)) now.current.close()
    }
    const key = (e: globalThis.KeyboardEvent) => e.key === "Escape" && now.current.close()
    document.addEventListener("pointerdown", press, true)
    document.addEventListener("keydown", key)
    return () => {
      document.removeEventListener("pointerdown", press, true)
      document.removeEventListener("keydown", key)
    }
  }, [open])
}

/** What a small word or an emoji has to say: on passing over it, on reaching it with
 *  the keyboard, or on a tap. `onPress`: what a mouse or the keyboard does with it;
 *  a finger gets it as a button, `pressLabel`, in what opens. */
export function Hint({ children, hint, label, end, onPress, pressLabel, className }: {
  children: ReactNode
  hint: ReactNode
  label: string
  end?: boolean
  onPress?: () => void
  pressLabel?: string
  className?: string
}) {
  const button = useRef<HTMLButtonElement>(null)
  const [open, setOpen] = useState<false | "over" | "tap">(false)
  const finger = useRef(false)
  useLeave(!!open, () => button.current, () => setOpen(false))
  return (
    <>
      <button
        ref={button}
        type="button"
        aria-label={label}
        className={className}
        onPointerDown={(e) => (finger.current = e.pointerType === "touch")}
        onPointerEnter={(e) => e.pointerType !== "touch" && setOpen((o) => o || "over")}
        onPointerLeave={(e) => e.pointerType !== "touch" && setOpen((o) => (o === "over" ? false : o))}
        onFocus={(e) => e.currentTarget.matches(":focus-visible") && setOpen((o) => o || "over")}
        onBlur={() => setOpen((o) => (o === "over" ? false : o))}
        onKeyDown={() => (finger.current = false)}
        onClick={() => {
          if (onPress && !finger.current) {
            setOpen(false)
            onPress()
          } else setOpen((o) => (o === "tap" ? false : "tap"))
        }}
      >
        {children}
      </button>
      {open && button.current && (
        <Floating
          anchor={button.current}
          end={end}
          role="tooltip"
          className="max-h-60 max-w-72 overflow-y-auto rounded-lg bg-zinc-800 px-2.5 py-1.5 text-xs break-words whitespace-pre-wrap text-white shadow-lg"
        >
          {hint}
          {onPress && open === "tap" && (
            <button
              type="button"
              className="mt-1.5 block min-h-9 w-full rounded-md bg-white/15 px-3 font-semibold"
              onClick={() => {
                setOpen(false)
                onPress()
              }}
            >
              {pressLabel}
            </button>
          )}
        </Floating>
      )}
    </>
  )
}

const groupName = (group: EmojiGroup) =>
  ({
    faces: translate("Faces"),
    people: translate("Hands and people"),
    hearts: translate("Hearts and symbols"),
    nature: translate("Animals and nature"),
    food: translate("Food and drink"),
    travel: translate("Travel"),
    things: translate("Things"),
  })[group]

const COLUMNS = 7

function Picker({ anchor, mine, below, end, focus, onPick }: {
  anchor: HTMLElement
  mine: string | null
  below: boolean
  end: boolean
  focus: boolean
  onPick: (emoji: string) => void
}) {
  const { t } = useT()
  const [more, setMore] = useState(false)
  const first = useRef<HTMLButtonElement>(null)
  const all = useRef<HTMLDivElement>(null)
  useEffect(() => {
    if (focus) first.current?.focus({ preventScroll: true })
  }, [focus])
  useEffect(() => {
    if (more && focus) all.current?.querySelector("button")?.focus({ preventScroll: true })
  }, [more, focus])

  function arrows(e: KeyboardEvent<HTMLDivElement>) {
    const step = { ArrowRight: 1, ArrowLeft: -1, ArrowDown: COLUMNS, ArrowUp: -COLUMNS }[e.key]
    if (!step) return
    const buttons = [...e.currentTarget.querySelectorAll("button")]
    e.preventDefault()
    buttons[Math.max(0, Math.min(buttons.indexOf(e.target as HTMLButtonElement) + step, buttons.length - 1))]?.focus()
  }

  const face = (emoji: string, ref?: typeof first) => {
    const on = !!mine && sameEmoji(mine, emoji)
    return (
      <button
        key={emoji}
        ref={ref}
        type="button"
        aria-pressed={on}
        title={on ? t("Remove the reaction") : undefined}
        onClick={() => onPick(on ? "" : emoji)}
        className={cn(
          "flex size-10 shrink-0 items-center justify-center rounded-full text-2xl leading-none transition hover:bg-zinc-100 focus-visible:outline-2 focus-visible:outline-brand-600",
          on && "bg-brand-100 hover:bg-brand-100",
        )}
      >
        {emoji}
      </button>
    )
  }
  const quick = mine && !QUICK.some((q) => sameEmoji(q, mine)) ? [...QUICK, mine] : QUICK
  return (
    <Floating
      anchor={anchor}
      below={below}
      end={end}
      role="dialog"
      aria-label={t("React to this message")}
      onKeyDown={arrows}
      className={cn("border border-zinc-200 bg-white p-1 shadow-lg", more ? "rounded-2xl" : "rounded-full")}
    >
      <div className="flex">
        {quick.map((emoji, i) => face(emoji, i ? undefined : first))}
        {!more && (
          <button
            type="button"
            aria-label={t("More emojis")}
            title={t("More emojis")}
            onClick={() => setMore(true)}
            className="flex size-10 shrink-0 items-center justify-center rounded-full bg-zinc-100 text-zinc-600 hover:bg-zinc-200 focus-visible:outline-2 focus-visible:outline-brand-600"
          >
            <Plus className="size-5" aria-hidden />
          </button>
        )}
      </div>
      {more && (
        <div ref={all} className="max-h-64 w-min overflow-y-auto overscroll-contain border-t border-zinc-100">
          {(Object.keys(EMOJIS) as EmojiGroup[]).map((group) => (
            <section key={group} aria-label={groupName(group)}>
              <p className="px-2 pt-2 pb-1 text-xs font-medium text-zinc-500">{groupName(group)}</p>
              <div className="grid grid-cols-[repeat(7,2.5rem)]">{EMOJIS[group].map((emoji) => face(emoji))}</div>
            </section>
          ))}
        </div>
      )}
    </Floating>
  )
}

/** A bubble with its reactions. `onReact` ("" takes the hotel's away) only where
 *  WhatsApp takes one: without it nothing is offered, and what there is can be read. */
export function ReactionsOn({ ours, guest, reactions, onReact, className, children }: {
  ours: boolean
  guest: string
  reactions: Reaction[]
  onReact?: (emoji: string) => void
  className?: string
  children: ReactNode
}) {
  const { t } = useT()
  const frame = useRef<HTMLDivElement>(null)
  const trigger = useRef<HTMLButtonElement>(null)
  const [open, setOpen] = useState<false | "finger" | "button">(false)
  const mine = reactions.find((r) => r.by === "property")?.emoji ?? null
  const may = !!onReact
  useLeave(!!open, () => trigger.current, () => close())
  useEffect(() => {
    if (!may) setOpen(false)
  }, [may])

  function close() {
    if (open === "button") trigger.current?.focus({ preventScroll: true })
    setOpen(false)
  }

  // a finger held on the bubble; the phone goes on with its own (selecting the text)
  const held = useRef<{ x: number; y: number; timer: number } | null>(null)
  const justHeld = useRef(false)
  const release = () => {
    if (held.current) clearTimeout(held.current.timer)
    held.current = null
  }
  useEffect(() => release, [])
  function press(e: PointerEvent) {
    justHeld.current = false
    release()
    if (!may || e.pointerType !== "touch" || !e.isPrimary) return
    held.current = {
      x: e.clientX,
      y: e.clientY,
      timer: window.setTimeout(() => {
        justHeld.current = true
        setOpen("finger")
      }, HOLD_MS),
    }
  }
  function drag(e: PointerEvent) {
    if (held.current && Math.hypot(e.clientX - held.current.x, e.clientY - held.current.y) > 10) release()
  }

  return (
    <div
      ref={frame}
      className={cn("group/bubble relative", reactions.length > 0 && "pb-3.5", className)}
      onPointerDown={press}
      onPointerMove={drag}
      onPointerUp={release}
      onPointerCancel={release}
      onClickCapture={(e) => {
        if (!justHeld.current) return
        justHeld.current = false // letting go is not a press on the photo under the finger
        if (!(e.target as Element).closest("[data-floating]")) {
          e.preventDefault()
          e.stopPropagation()
        }
      }}
    >
      {children}
      {may && (
        <button
          ref={trigger}
          type="button"
          aria-label={t("React to this message")}
          title={t("React to this message")}
          aria-haspopup="dialog"
          aria-expanded={!!open}
          onClick={() => (open ? close() : setOpen("button"))}
          className={cn(
            "absolute top-1/2 flex size-8 -translate-y-1/2 items-center justify-center rounded-full border border-zinc-200 bg-white text-zinc-500 shadow-sm transition-opacity hover:text-zinc-800 focus-visible:opacity-100 focus-visible:outline-2 focus-visible:outline-brand-600 group-hover/bubble:opacity-100 pointer-coarse:pointer-events-none",
            ours ? "right-full mr-1.5" : "left-full ml-1.5",
            open === "button" ? "opacity-100" : "opacity-0",
          )}
        >
          <SmilePlus className="size-4" aria-hidden />
        </button>
      )}
      {reactions.length > 0 && (
        <div
          className={cn(
            "absolute bottom-0 flex h-6 items-center rounded-full border border-zinc-200 bg-white px-0.5 shadow-sm",
            ours ? "right-3" : "left-3",
          )}
        >
          {reactions.map((r) => {
            const who =
              r.by === "guest"
                ? t("{name} reacted with {emoji}", { name: guest, emoji: r.emoji })
                : t("The hotel reacted with {emoji}", { emoji: r.emoji })
            const take = r.by === "property" && onReact ? () => onReact("") : undefined
            return (
              <Hint
                key={r.by}
                end={ours}
                hint={who}
                label={take ? `${who}. ${t("Remove the reaction")}` : who}
                onPress={take}
                pressLabel={t("Remove the reaction")}
                className="relative rounded-full px-1 text-sm leading-none after:absolute after:-inset-y-2 after:inset-x-0 focus-visible:outline-2 focus-visible:outline-brand-600"
              >
                {r.emoji}
              </Hint>
            )
          })}
        </div>
      )}
      {open && onReact && frame.current && (
        <Picker
          anchor={frame.current}
          mine={mine}
          below={open === "finger"}
          end={ours}
          focus={open === "button"}
          onPick={(emoji) => {
            close()
            onReact(emoji)
          }}
        />
      )}
    </div>
  )
}
