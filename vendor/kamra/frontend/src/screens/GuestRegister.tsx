/*  The guest register of the Ministry of the Interior (86C): everybody who has
    come in, ready for the CSV its portal loads («Descargar CSV para el Ministerio del Interior»).
    Only where the country's pack keeps one (locale().guest_register); the
    server is kamra_uy.guest_register.

    The portal refuses the WHOLE file if one line is wrong or one person is
    there already. So: who the desk registered by hand is said with one press
    on their own line (and its line stays where it was, to press the next), and
    nobody counts as registered until the desk says what the portal answered. */

import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from "react"
import { Link, useOutletContext } from "react-router-dom"
import { AlertTriangle, ArrowLeft, Check, CheckCircle2, Clock, Download, ExternalLink, Undo2 } from "lucide-react"

import type { ShellContext } from "../AppShell"
import GuestRegisterPerson from "../components/GuestRegisterPerson"
import { Button } from "../components/ui/button"
import { call, getCurrentProperty } from "../lib/api"
import { t as translate, uiDateLocale, useT } from "../lib/i18n"
import { serverError } from "../lib/resource"
import { reservationPath } from "../lib/routing"
import { cn } from "../lib/utils"

export const API = "kamra_uy.guest_register"
const PORTAL = "https://poblacionflotante.minterior.gub.uy"

export interface RegisterPerson {
  reservation: string
  row: string | null
  guest: string | null
  name: string
  first_names: string
  last_names: string
  room: string
  check_in: string
  check_out: string | null
  gender: string | null
  residence: string | null
  residence_proposed: boolean
  has_birth: boolean
  missing: string[]
  unknown_countries: string[]
  overdue: boolean
  same_as: { name: string; room: string } | null
  error_line: number | null
  ready: boolean
}
interface Nameless { reservation: string; room: string; guest_name: string; count: number; check_in: string; overdue: boolean }
interface SentFile {
  name: string
  at: string
  by: string
  people: { line: number; reservation: string; name: string; room: string }[]
}
interface Registered {
  entry: string; reservation: string; row: string | null; name: string; room: string
  check_in: string; by_hand: boolean; at: string; by: string | null
}
interface Change { entry: string; reservation: string; name: string; room: string; was: string; now: string }
export interface RegisterState {
  people: RegisterPerson[]
  nameless: Nameless[]
  files: SentFile[]
  registered: Registered[]
  changes: Change[]
  ever_downloaded: boolean
  need_birth: boolean
}

const keyOf = (p: { reservation: string; row: string | null }) => `${p.reservation}|${p.row ?? ""}`

const MISSING: Record<string, string> = {
  last_name: "last name",
  first_name: "first name",
  document: "document number",
  document_type: "type of document",
  document_country: "country of the document",
  sex: "sex",
  nationality: "nationality",
  residence: "country of residence",
  birth: "date of birth",
}

export function countryOf(code: string | null, lang: string): string {
  if (!code) return ""
  try {
    return new Intl.DisplayNames([lang], { type: "region" }).of(code) ?? code
  } catch {
    return code
  }
}

const day = (iso: string | null) =>
  iso ? new Date(`${iso.slice(0, 10)}T00:00:00`).toLocaleDateString(uiDateLocale(undefined), { day: "2-digit", month: "2-digit" }) : ""
const moment = (at: string) =>
  at ? new Date(at.replace(" ", "T")).toLocaleString(uiDateLocale(undefined),
    { day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit", hour12: false }) : ""

/** The file as the server wrote it: UTF-8 and no BOM, which the portal takes as part of the first number. */
function saveFile(name: string, content: string) {
  const url = URL.createObjectURL(new Blob([content], { type: "text/csv;charset=utf-8" }))
  const a = document.createElement("a")
  a.href = url
  a.download = name
  a.click()
  window.setTimeout(() => URL.revokeObjectURL(url), 10_000)
}

export default function GuestRegister() {
  const { t, tn, lang } = useT()
  const { refreshKey } = useOutletContext<ShellContext>()
  const property = getCurrentProperty()
  const [state, setState] = useState<RegisterState | null>(null)
  // everybody seen since the page was opened, in the order they came: a line that is done stays in its place
  const [seen, setSeen] = useState<RegisterPerson[]>([])
  const [busy, setBusy] = useState<Set<string>>(new Set())
  const [error, setError] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)
  const [open, setOpen] = useState<string | null>(null)
  const line = useRef<Promise<unknown>>(Promise.resolve())

  const show = useCallback((s: RegisterState) => {
    setState(s)
    setSeen((old) => {
      const now = new Map(s.people.map((p) => [keyOf(p), p]))
      const known = new Set(old.map(keyOf))
      return [...old.map((p) => now.get(keyOf(p)) ?? p), ...s.people.filter((p) => !known.has(keyOf(p)))]
    })
  }, [])

  const load = useCallback(() => {
    call<RegisterState>(`${API}.state`, { property })
      .then((s) => { setSeen([]); show(s); setError(null) })
      .catch((e) => setError(serverError(e)))
  }, [property, show])
  useEffect(load, [load, refreshKey])

  /** One after another, in the order they were pressed: each answer is the whole page. */
  const run = useCallback((keys: string[], method: string, args: Record<string, unknown>) => {
    setBusy((b) => new Set([...b, ...keys]))
    setError(null)
    setNotice(null)
    const done = line.current.then(async () => {
      try {
        show(await call<RegisterState>(`${API}.${method}`, args))
      } catch (e) {
        setError(serverError(e))
      } finally {
        setBusy((b) => new Set([...b].filter((k) => !keys.includes(k))))
      }
    })
    line.current = done
    return done
  }, [show])

  const people = useMemo(() => new Map((state?.people ?? []).map((p) => [keyOf(p), p])), [state])
  const registered = useMemo(() => new Map((state?.registered ?? []).map((r) => [keyOf(r), r])), [state])

  if (!state) {
    return error
      ? <p role="alert" className="rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-sm text-rose-700">{translate(error)}</p>
      : <p className="px-4 py-10 text-center text-sm text-zinc-400">{t("Loading…")}</p>
  }

  const ready = state.people.filter((p) => p.ready).length
  const held = state.people.length - ready
  const lacking = state.nameless.reduce((n, x) => n + x.count, 0)
  const shown = seen.filter((p) => people.has(keyOf(p)) || registered.has(keyOf(p)))
  const rooms = new Map<string, { room: string; people: RegisterPerson[]; nameless?: Nameless }>()
  for (const p of shown) {
    const group = rooms.get(p.reservation) ?? { room: p.room, people: [] }
    group.people.push(p)
    rooms.set(p.reservation, group)
  }
  for (const n of state.nameless) {
    const group = rooms.get(n.reservation) ?? { room: n.room, people: [] }
    rooms.set(n.reservation, { ...group, nameless: n })
  }

  const mark = (who: RegisterPerson[]) => {
    setOpen(null)
    void run(who.map(keyOf), "already_registered",
      { property, people: JSON.stringify(who.map((p) => ({ reservation: p.reservation, row: p.row }))) })
  }
  const save = (p: RegisterPerson, values: Record<string, string>) =>
    void run([keyOf(p)], "save_person", { reservation: p.reservation, row: p.row, values: JSON.stringify(values) })

  async function download(again?: string) {
    setError(null)
    setNotice(null)
    setBusy((b) => new Set([...b, "download"]))
    try {
      await line.current
      const f = await call<{ filename: string; content: string }>(
        again ? `${API}.download_again` : `${API}.download`, again ? { file: again } : { property })
      saveFile(f.filename, f.content)
      show(await call<RegisterState>(`${API}.state`, { property }))
      window.scrollTo({ top: 0 })
    } catch (e) {
      setError(serverError(e))
    } finally {
      setBusy((b) => new Set([...b].filter((k) => k !== "download")))
    }
  }

  return (
    <div className="max-w-4xl space-y-4">
      <header>
        <Link to="/in-house?tab=in-house" className="inline-flex items-center gap-1 text-xs font-medium text-brand-700 hover:underline">
          <ArrowLeft className="size-3.5" aria-hidden />{t("In House")}
        </Link>
        <h1 className="mt-1 text-xl font-semibold text-zinc-900">{t("Guest register of the Ministry of the Interior")}</h1>
        <p className="text-sm text-zinc-500">
          {t("Each guest has to be on the ministry's portal within 12 hours of coming in.")}
        </p>
      </header>

      {error && (
        <p role="alert" className="rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-sm text-rose-700">{translate(error)}</p>
      )}
      {notice && <p role="status" className="rounded-lg border border-zinc-200 bg-zinc-50 px-3 py-2 text-sm text-zinc-700">{notice}</p>}

      {state.files.map((f) => (
        <WaitingFile key={f.name} file={f} busy={busy.has(f.name) || busy.has("download")}
          onAgain={() => void download(f.name)}
          onAnswer={(ok) => void run([f.name], "answer", { file: f.name, accepted: ok ? 1 : 0 }).then(() => {
            if (!ok) setNotice(translate("They are back on the list, each with the line they had. If the portal says that somebody was already there, press \"Already on the portal\" on that person and download again."))
          })} />
      ))}

      {state.changes.length > 0 && (
        <section className="rounded-xl border border-amber-300 bg-amber-50 p-3">
          <h2 className="text-sm font-semibold text-amber-900">{t("Change the departure on the portal")}</h2>
          <ul className="mt-1 divide-y divide-amber-200">
            {state.changes.map((c) => (
              <li key={c.entry} className="flex flex-wrap items-center justify-between gap-2 py-2 text-sm text-zinc-800">
                <span>
                  <strong className="font-medium">{c.name}</strong>{c.room && `, ${t("room {n}", { n: c.room })}`}{": "}
                  {t("from {was} to {now}", { was: day(c.was), now: day(c.now) })}
                </span>
                <Button variant="outline" disabled={busy.has(c.entry)}
                  onClick={() => void run([c.entry], "check_out_changed", { entry: c.entry, check_out: c.now })}>
                  <Check className="size-4" aria-hidden />{t("Changed on the portal")}
                </Button>
              </li>
            ))}
          </ul>
        </section>
      )}

      {!state.ever_downloaded && state.people.length > 0 && (
        <p className="flex gap-2 rounded-xl border border-amber-300 bg-amber-50 p-3 text-sm text-amber-950">
          <AlertTriangle className="mt-0.5 size-4 shrink-0 text-amber-600" aria-hidden />
          <span>{t("Before the first download, mark who you already registered by hand on the portal: if one person is repeated, the portal refuses the whole file.")}</span>
        </p>
      )}

      <div className="flex flex-wrap items-center gap-x-4 gap-y-2">
        <Button disabled={!ready || busy.size > 0} onClick={() => void download()} className="py-2">
          <Download className="size-4" aria-hidden />{t("Download CSV ({n})", { n: ready })}
        </Button>
        <p className="text-sm text-zinc-600">
          {!state.people.length && !lacking
            ? t("Nobody is left to register.")
            : !held && !lacking
              ? t("Everybody on the list is ready.")
              : [held && tn(held, "{n} person stays out: something is missing.", "{n} people stay out: something is missing."),
                lacking && tn(lacking, "{n} person has no name yet.", "{n} people have no name yet.")].filter(Boolean).join(" ")}
        </p>
      </div>

      {rooms.size > 0 && (
        <div className="space-y-3">
          {[...rooms].map(([reservation, g]) => {
            const left = g.people.filter((p) => people.has(keyOf(p)))
            const first = g.people[0]
            return (
              <section key={reservation} className="overflow-hidden rounded-xl border border-zinc-200 bg-white shadow-sm">
                <div className="flex flex-wrap items-center justify-between gap-2 border-b border-zinc-100 bg-zinc-50 px-3 py-2 sm:px-4">
                  <h2 className="text-sm font-semibold text-zinc-900">
                    {g.room ? t("Room {n}", { n: g.room }) : t("No room")}
                    <span className="ms-2 whitespace-nowrap text-xs font-normal tabular-nums text-zinc-500">
                      {day(first?.check_in ?? g.nameless?.check_in ?? null)}{first?.check_out && ` – ${day(first.check_out)}`}
                    </span>
                  </h2>
                  {left.length > 1 && (
                    <button type="button" disabled={left.some((p) => busy.has(keyOf(p)))} onClick={() => mark(left)}
                      className="rounded-md px-2 py-1.5 text-xs font-medium text-brand-700 hover:bg-brand-50 disabled:opacity-50">
                      {t("The whole room is already on the portal")}
                    </button>
                  )}
                </div>
                <ul className="divide-y divide-zinc-100">
                  {g.people.map((p) => {
                    const key = keyOf(p)
                    const done = registered.get(key)
                    if (!people.has(key) && done) {
                      return (
                        <li key={key} className="flex items-center justify-between gap-2 px-3 py-2.5 text-sm sm:px-4">
                          <span className="flex min-w-0 items-center gap-2 text-zinc-500">
                            <CheckCircle2 className="size-4 shrink-0 text-emerald-600" aria-hidden />
                            <span><span className="text-zinc-700">{p.name}</span>{" · "}{t("on the portal")}</span>
                          </span>
                          <button type="button" disabled={busy.has(key)}
                            onClick={() => void run([key], "back_to_list", { property, entries: JSON.stringify([done.entry]) })}
                            className="inline-flex shrink-0 items-center gap-1 rounded-md px-2 py-1.5 text-xs font-medium text-brand-700 hover:bg-brand-50 disabled:opacity-50">
                            <Undo2 className="size-3.5" aria-hidden />{t("Undo")}
                          </button>
                        </li>
                      )
                    }
                    return (
                      <Person key={key} person={p} lang={lang} busy={busy.has(key)} open={open === key}
                        onOpen={() => setOpen(open === key ? null : key)} onMark={() => mark([p])}
                        onSave={(values) => save(p, values)}
                        onSaved={(s, text) => { show(s); setOpen(null); setNotice(text) }} />
                    )
                  })}
                  {g.nameless && (
                    <li className="flex flex-wrap items-center justify-between gap-2 px-3 py-2.5 text-sm sm:px-4">
                      <span className="text-amber-800">
                        {tn(g.nameless.count, "{n} person still has to be written down", "{n} people still have to be written down")}
                        {!g.people.length && ` · ${t("Booking of {name}", { name: g.nameless.guest_name })}`}
                      </span>
                      <span className="flex flex-wrap gap-2">
                        <Link to={reservationPath(reservation)}
                          className="rounded-lg border border-zinc-300 bg-white px-3 py-1.5 text-sm font-medium text-zinc-800 hover:bg-zinc-100">
                          {t("Open the stay")}
                        </Link>
                        <Button variant="ghost" disabled={busy.has(reservation)}
                          onClick={() => void run([reservation], "nobody_else", { reservation })}>{t("Nobody else came")}</Button>
                      </span>
                    </li>
                  )}
                </ul>
              </section>
            )
          })}
        </div>
      )}

      {state.registered.length > 0 && (
        <details className="rounded-xl border border-zinc-200 bg-white">
          <summary className="cursor-pointer px-4 py-3 text-sm font-medium text-zinc-700">
            {t("Already registered ({n})", { n: state.registered.length })}
          </summary>
          <ul className="divide-y divide-zinc-100 border-t border-zinc-100">
            {state.registered.map((r) => (
              <li key={r.entry} className="flex items-center justify-between gap-2 px-4 py-2 text-sm">
                <span className="min-w-0">
                  <span className="text-zinc-800">{r.name}</span>
                  <span className="block text-xs text-zinc-500">
                    {[r.room && t("Room {n}", { n: r.room }), day(r.check_in),
                      r.by_hand ? t("registered by hand") : t("in a file"), r.by && `${r.by}, ${moment(r.at)}`].filter(Boolean).join(" · ")}
                  </span>
                </span>
                <button type="button" disabled={busy.has(r.entry)}
                  onClick={() => void run([r.entry], "back_to_list", { property, entries: JSON.stringify([r.entry]) })}
                  className="shrink-0 rounded-md px-2 py-1.5 text-xs font-medium text-brand-700 hover:bg-brand-50 disabled:opacity-50">
                  {t("Back to the list")}
                </button>
              </li>
            ))}
          </ul>
        </details>
      )}
    </div>
  )
}

function WaitingFile({ file, busy, onAgain, onAnswer }: {
  file: SentFile
  busy: boolean
  onAgain: () => void
  onAnswer: (accepted: boolean) => void
}) {
  const { t, tn } = useT()
  return (
    <section className="rounded-xl border-2 border-brand-600 bg-white p-4">
      <div className="flex flex-wrap items-baseline justify-between gap-2">
        <h2 className="text-sm font-semibold text-zinc-900">
          {tn(file.people.length, "File of {n} person: what did the portal say?", "File of {n} people: what did the portal say?")}
        </h2>
        <span className="text-xs tabular-nums text-zinc-500">{file.by} · {moment(file.at)}</span>
      </div>
      <p className="mt-1 text-sm text-zinc-600">
        {t("They are not registered until you upload the file and the portal accepts it.")}
      </p>
      <ol className="mt-2 list-decimal space-y-0.5 ps-5 text-sm text-zinc-700">
        <li>
          <a href={PORTAL} target="_blank" rel="noopener noreferrer"
            className="inline-flex items-center gap-1 font-medium text-brand-700 hover:underline">
            {t("Open the ministry's portal")}<ExternalLink className="size-3.5" aria-hidden />
          </a>
        </li>
        <li>{t("Press \"Carga masiva .CSV\", then \"Examinar\", and pick the file.")}</li>
        <li>{t("Press \"Subir\" and then \"Procesar\".")}</li>
        <li>{t("A blue message: it accepted the file. A red one: it gave an error, and says the line.")}</li>
      </ol>
      <div className="mt-3 flex flex-wrap gap-2">
        <Button disabled={busy} onClick={() => onAnswer(true)}><Check className="size-4" aria-hidden />{t("The portal accepted it")}</Button>
        <Button variant="outline" disabled={busy} onClick={() => onAnswer(false)}>{t("It gave an error")}</Button>
        <Button variant="ghost" disabled={busy} onClick={onAgain}><Download className="size-4" aria-hidden />{t("Download it again")}</Button>
      </div>
      <details className="mt-3" open={file.people.length <= 12}>
        <summary className="cursor-pointer text-xs font-medium text-zinc-600">{t("Who is on each line")}</summary>
        <ol className="mt-1 grid gap-x-6 text-sm sm:grid-cols-2">
          {file.people.map((p) => (
            <li key={p.line} className="flex gap-2 py-0.5">
              <span className="w-14 shrink-0 tabular-nums text-zinc-500">{t("Line {n}", { n: p.line })}</span>
              <span className="text-zinc-800">{p.name}{p.room && <span className="text-zinc-500"> · {p.room}</span>}</span>
            </li>
          ))}
        </ol>
      </details>
    </section>
  )
}

function Person({ person: p, lang, busy, open, onOpen, onMark, onSave, onSaved }: {
  person: RegisterPerson
  lang: string
  busy: boolean
  open: boolean
  onOpen: () => void
  onMark: () => void
  onSave: (values: Record<string, string>) => void
  onSaved: (state: RegisterState, notice: string | null) => void
}) {
  const { t } = useT()
  const sex = p.missing.includes("sex")
  const rest = p.missing.filter((m) => MISSING[m] && m !== "sex")
  const facts: ReactNode[] = []
  if (p.residence_proposed && !p.missing.includes("residence")) {
    facts.push(t("Lives in {country} (from the document)", { country: countryOf(p.residence, lang) }))
  }
  if (!p.has_birth && !p.missing.includes("birth")) facts.push(t("no date of birth"))
  return (
    <li className="px-3 py-2.5 sm:px-4">
      <div className="flex flex-col gap-2 sm:flex-row sm:items-center sm:justify-between">
        <div className="min-w-0 text-sm">
          <p className="flex flex-wrap items-center gap-x-2 gap-y-1">
            <span className="font-medium text-zinc-900">{p.name}</span>
            {p.ready && <span className="inline-flex items-center gap-1 text-xs font-medium text-emerald-700"><Check className="size-3.5" aria-hidden />{t("Ready")}</span>}
            {p.overdue && <span className="inline-flex items-center gap-1 whitespace-nowrap rounded-full bg-rose-50 px-2 py-0.5 text-xs font-medium text-rose-700"><Clock className="size-3" aria-hidden />{t("over 12 hours")}</span>}
            {p.error_line && <span className="whitespace-nowrap rounded-full bg-zinc-100 px-2 py-0.5 text-xs text-zinc-700">{t("Line {n} of the file with the error", { n: p.error_line })}</span>}
          </p>
          {(sex || rest.length > 0) && (
            <p className="mt-0.5 text-amber-800">
              {t("Missing: {what}", { what: [sex && t("sex"), ...rest.map((m) => t(MISSING[m]))].filter(Boolean).join(", ") })}
              {p.missing.includes("birth") && !open && <>. {t("Put the date in \"Complete\".")}</>}
            </p>
          )}
          {p.missing.includes("country") && (
            <p className="mt-0.5 text-amber-800">
              {t("The portal does not have {country} on its list: register this person by hand.",
                { country: p.unknown_countries.map((c) => countryOf(c, lang)).join(", ") })}
            </p>
          )}
          {p.same_as && (
            <p className="mt-0.5 text-amber-800">
              {t("Same document as {name}, room {n}. If it is somebody else, write who it is in the stay.", { name: p.same_as.name, n: p.same_as.room })}{" "}
              <Link to={reservationPath(p.reservation)} className="font-medium underline">{t("Open the stay")}</Link>
            </p>
          )}
          {facts.length > 0 && <p className="mt-0.5 text-xs text-zinc-500">{facts.join(" · ")}</p>}
        </div>
        <div className="flex flex-wrap items-center gap-2 sm:shrink-0 sm:justify-end">
          {sex && (
            <span role="group" aria-label={t("Sex of {name}", { name: p.name })} className="inline-flex overflow-hidden rounded-lg border border-zinc-300">
              {(["Female", "Male"] as const).map((g) => (
                <button key={g} type="button" disabled={busy} aria-label={t(g)} onClick={() => onSave({ gender: g })}
                  className={cn("min-w-11 px-3 py-1.5 text-sm font-semibold text-zinc-800 hover:bg-brand-50 disabled:opacity-50",
                    g === "Male" && "border-s border-zinc-300")}>
                  {g === "Female" ? "F" : "M"}
                </button>
              ))}
            </span>
          )}
          <Button variant="outline" disabled={busy} aria-expanded={open} onClick={onOpen}>
            {p.missing.length || !p.has_birth ? t("Complete") : t("See or correct")}
          </Button>
          <Button variant="outline" disabled={busy} onClick={onMark}>{t("Already on the portal")}</Button>
        </div>
      </div>
      {p.missing.includes("names") && !open && (
        <div className="mt-2 flex flex-wrap items-center gap-x-3 gap-y-2 rounded-lg bg-amber-50 px-3 py-2 text-sm text-zinc-800">
          <span>{t("First names")}: <strong className="font-medium">{p.first_names}</strong></span>
          <span>{t("Last names")}: <strong className="font-medium">{p.last_names}</strong></span>
          <span className="flex gap-2">
            <Button variant="outline" disabled={busy} onClick={() => onSave({ first_names: p.first_names, last_names: p.last_names })}>
              {t("That is right")}
            </Button>
            <Button variant="ghost" disabled={busy} onClick={onOpen}>{t("Correct")}</Button>
          </span>
        </div>
      )}
      {open && <GuestRegisterPerson person={p} onCancel={onOpen} onSaved={onSaved} />}
    </li>
  )
}
