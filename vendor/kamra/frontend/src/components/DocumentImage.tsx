/*  A picture kept of a guest (their ID, visa, address proof or photo), opened
    in large over the screen on a press: as large as fits, and at its real size
    on another one (or closer, with the wheel or two fingers), moved by dragging.
    Escape, the close button or a press outside close it and nothing under it.
    A PDF opens in another tab. */

import { useEffect, useLayoutEffect, useRef, useState, type PointerEvent as Press } from "react"
import { createPortal } from "react-dom"
import { FileText, X } from "lucide-react"
import { stayDocument, type StayDocument } from "../lib/api"
import { useEscapeLayer } from "../lib/escapeLayer"
import { serverError } from "../lib/resource"
import { useT } from "../lib/i18n"
import { cn } from "../lib/utils"

const PDF = "data:application/pdf"
export const isPdf = (src: string) => src.startsWith(PDF) || /\.pdf(\?|$)/i.test(src)

function openPdf(src: string) {
  if (!src.startsWith(PDF)) { window.open(src, "_blank", "noopener"); return }
  // the browser opens no data: address in a tab of its own
  const bytes = Uint8Array.from(atob(src.slice(src.indexOf(",") + 1)), (c) => c.charCodeAt(0))
  const url = URL.createObjectURL(new Blob([bytes], { type: "application/pdf" }))
  window.open(url, "_blank", "noopener")
  window.setTimeout(() => URL.revokeObjectURL(url), 60_000)
}

/** The picture in small, as `className` says; pressed, it opens in large. */
export default function DocumentImage({ src, alt, className }: { src: string; alt: string; className?: string }) {
  const { t } = useT()
  const [big, setBig] = useState(false)
  const pdf = isPdf(src)
  return (
    <>
      <button type="button" data-only-shows="" title={t("Open full size")} aria-label={pdf ? `${alt} (PDF)` : undefined} onClick={() => (pdf ? openPdf(src) : setBig(true))}
        className="block w-fit max-w-full cursor-zoom-in rounded-lg focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-brand-600">
        {pdf ? (
          <span className="flex items-center gap-1.5 rounded-lg border border-zinc-200 px-3 py-2 text-sm font-medium text-brand-700">
            <FileText className="size-4 shrink-0" aria-hidden />PDF
          </span>
        ) : <img src={src} alt={alt} className={className} />}
      </button>
      {big && <Viewer src={src} alt={alt} onClose={() => setBig(false)} />}
    </>
  )
}

const MARGIN = 12
const CLOSEST = 4

/** `scale` null: as large as fits. x, y: how far the picture's centre is from the screen's. */
interface View { scale: number | null; x: number; y: number }
const FIT: View = { scale: null, x: 0, y: 0 }

function Viewer({ src, alt, onClose }: { src: string; alt: string; onClose: () => void }) {
  const { t } = useT()
  const box = useRef<HTMLDivElement>(null)
  const close = useRef<HTMLButtonElement>(null)
  const [room, setRoom] = useState({ w: 0, h: 0 })
  const [size, setSize] = useState<{ w: number; h: number } | null>(null)
  const [view, setView] = useState<View>(FIT)
  useEscapeLayer(onClose)

  useEffect(() => {
    const before = document.activeElement
    close.current?.focus()
    return () => { if (before instanceof HTMLElement) before.focus() }
  }, [])

  useLayoutEffect(() => {
    const el = box.current
    if (!el) return
    const measure = () => setRoom({ w: el.clientWidth, h: el.clientHeight })
    measure()
    const watch = new ResizeObserver(measure)
    watch.observe(el)
    return () => watch.disconnect()
  }, [])

  const fit = size ? Math.min((room.w - 2 * MARGIN) / size.w, (room.h - 2 * MARGIN) / size.h) : 1
  const scale = view.scale ?? fit
  const near = view.scale !== null

  /** Never past its own edges: what is seen is always the picture. */
  function within(v: View): View {
    if (!size || v.scale === null) return FIT
    const x = Math.max(0, (size.w * v.scale - room.w) / 2 + MARGIN)
    const y = Math.max(0, (size.h * v.scale - room.h) / 2 + MARGIN)
    return { scale: v.scale, x: Math.min(x, Math.max(-x, v.x)), y: Math.min(y, Math.max(-y, v.y)) }
  }
  /** To `to(scale now)`, with what is at that point of the screen staying there. */
  function zoom(to: (now: number) => number, atX: number, atY: number) {
    const px = atX - room.w / 2
    const py = atY - room.h / 2
    setView((v) => {
      const now = v.scale ?? fit
      const next = Math.min(Math.max(CLOSEST, fit * CLOSEST), to(now))
      if (next <= fit) return FIT
      return within({ scale: next, x: px - ((px - v.x) * next) / now, y: py - ((py - v.y) * next) / now })
    })
  }

  // the page under it does not scroll, nor the browser zoom: React's own wheel listener cannot stop them
  const wheel = useRef<(e: WheelEvent) => void>(() => {})
  wheel.current = (e) => {
    e.preventDefault()
    const by = e.deltaY * (e.deltaMode ? 16 : 1)
    zoom((now) => now * Math.exp(-by * (e.ctrlKey ? 0.01 : 0.002)), e.clientX, e.clientY)
  }
  useEffect(() => {
    const el = box.current
    const on = (e: WheelEvent) => wheel.current(e)
    el?.addEventListener("wheel", on, { passive: false })
    return () => el?.removeEventListener("wheel", on)
  }, [])

  const fingers = useRef(new Map<number, { x: number; y: number }>())
  const press = useRef({ x: 0, y: 0, onPicture: false, moved: false })

  function down(e: Press) {
    if (e.button) return
    if (!fingers.current.size) press.current = { x: e.clientX, y: e.clientY, onPicture: e.target instanceof HTMLImageElement, moved: false }
    else press.current.moved = true
    fingers.current.set(e.pointerId, { x: e.clientX, y: e.clientY })
    box.current?.setPointerCapture(e.pointerId)
  }
  function move(e: Press) {
    const last = fingers.current.get(e.pointerId)
    if (!last) return
    const now = { x: e.clientX, y: e.clientY }
    const other = [...fingers.current].find(([id]) => id !== e.pointerId)?.[1]
    fingers.current.set(e.pointerId, now)
    if (other) {
      const apart = (p: { x: number; y: number }) => Math.hypot(p.x - other.x, p.y - other.y) || 1
      zoom((s) => (s * apart(now)) / apart(last), (now.x + other.x) / 2, (now.y + other.y) / 2)
      return
    }
    if (Math.hypot(now.x - press.current.x, now.y - press.current.y) > 5) press.current.moved = true
    if (press.current.moved) setView((v) => within({ ...v, x: v.x + now.x - last.x, y: v.y + now.y - last.y }))
  }
  const up = (e: Press) => { fingers.current.delete(e.pointerId) }

  function click(e: React.MouseEvent) {
    e.stopPropagation() // not to the screen it was opened from
    if (press.current.moved) return
    if (!press.current.onPicture) { onClose(); return }
    if (near) setView(FIT)
    // its real size, or twice as large where it already fits at about that size
    else zoom(() => (fit < 0.8 ? 1 : fit * 2), e.clientX, e.clientY)
  }

  return createPortal(
    <div ref={box} role="dialog" aria-modal="true" aria-label={alt} data-only-shows=""
      className="fixed inset-0 z-[80] touch-none select-none overflow-hidden bg-black/85 print:hidden"
      onPointerDown={down} onPointerMove={move} onPointerUp={up} onPointerCancel={up} onClick={click}
      onKeyDown={(e) => { if (e.key === "Tab") e.preventDefault() }}>
      <img src={src} alt={alt} draggable={false}
        onLoad={(e) => setSize({ w: e.currentTarget.naturalWidth || 1, h: e.currentTarget.naturalHeight || 1 })}
        className={cn("absolute left-1/2 top-1/2 max-w-none bg-white", near ? "cursor-grab active:cursor-grabbing" : "cursor-zoom-in", !size && "invisible")}
        style={size ? {
          width: size.w * scale, height: size.h * scale,
          transform: `translate(-50%, -50%) translate(${view.x}px, ${view.y}px)`,
        } : undefined} />
      <button ref={close} type="button" aria-label={t("Close")} title={t("Close")}
        onPointerDown={(e) => e.stopPropagation()} onClick={(e) => { e.stopPropagation(); onClose() }}
        className="absolute end-3 top-3 flex size-11 items-center justify-center rounded-full bg-black/70 text-white hover:bg-black focus-visible:outline-2 focus-visible:outline-white">
        <X className="size-6" aria-hidden />
      </button>
    </div>,
    document.body,
  )
}

const NAMES = { id: "ID document", visa: "Visa", address: "Address proof" } as const

/** One document kept for a stay, read from the server: again only once it is another picture. */
export function StoredDocument({ reservation, doc, className, named = true }: {
  reservation: string
  doc: StayDocument
  className?: string
  /** says what it is and whose */
  named?: boolean
}) {
  const { t } = useT()
  const [src, setSrc] = useState<string | null>(null)
  const [err, setErr] = useState<string | null>(null)
  const { file } = doc
  useEffect(() => {
    let live = true
    stayDocument(reservation, doc)
      .then((r) => { if (live) { setSrc(r.data); setErr(null) } })
      .catch((e) => { if (live) { setSrc(null); setErr(serverError(e)) } })
    return () => { live = false }
  }, [reservation, file]) // eslint-disable-line react-hooks/exhaustive-deps
  const what = t(NAMES[doc.kind])
  return (
    <figure className="min-w-0">
      {named && (
        <figcaption className="mb-1 text-xs text-zinc-500">
          {what} · <span className="font-medium text-zinc-700">{doc.person}</span>
        </figcaption>
      )}
      {src ? <DocumentImage src={src} alt={`${what} · ${doc.person}`} className={className ?? "max-h-40 w-auto rounded-lg border border-zinc-200"} />
        : <p className={cn("text-xs", err ? "text-rose-700" : "text-zinc-400")}>{err ?? t("Loading the document…")}</p>}
    </figure>
  )
}
