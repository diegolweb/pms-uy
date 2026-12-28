/*  The front desk's scanner: the printer next to its computer.

    A web page cannot drive a scanner, so a small program on that computer does
    (deploy/recepcion/escaner in the hotel's repository). It listens on that
    computer alone; this asks it for the scan and hands back the picture, which
    each screen keeps through the same endpoint as an uploaded file. Once kept,
    the program prints it (printScan): it is told which of its own scans, never
    what to print. An older program gives no code for that and nothing is said.

    Which computer has one: the browser that opened the desk once with
    ?escaner=1 (the installer does; ?escaner=0 undoes it), or one already
    allowed to reach programs on its own computer where the program answers.
    Without that permission the page never calls it by itself: the browser would
    put its question in front of everyone, on every computer.

    A phone or a tablet (a finger as its main pointer) never scans: it keeps its
    own camera. */

import { useCallback, useEffect, useRef, useSyncExternalStore } from "react"
import { serverError } from "./api"
import { t as translate } from "./i18n"

const PROGRAM = "http://127.0.0.1:47931"
const MARK = "kamra.deskScanner"
const LONGEST_SCAN = 150_000
// it lets a scan under way finish first, then waits for the sheet
const LONGEST_PRINT = 270_000
const SENT_SHOWN = 60_000

export type ScanKind = "documento" | "domicilio" | "visado"
export interface ScanRequest {
  /** the person's name as the screen shows it: the program names its copy after it */
  nombre: string
  tipo: ScanKind
}
export interface Scan {
  /** the JPEG exactly as the scanner's program made it */
  data: string
  /** false: the computer could not keep its own copy */
  copied: boolean
  /** what to call it by to have it printed; null: that program does not print */
  code: string | null
  nombre: string
}

/** A scan that failed, already in words for the desk. */
class ScanError extends Error {}

/** What to tell the desk, of a scan or of saving it. */
export const scanFailure = (e: unknown) => (e instanceof ScanError ? e.message : serverError(e))

/** A mouse or trackpad as the main pointer: the desk's computer. */
export function deskPointer(): boolean {
  return typeof window !== "undefined" && typeof window.matchMedia === "function"
    && window.matchMedia("(pointer: fine)").matches
}

/** Reads ?escaner=1 or ?escaner=0 and takes it off the address. Before the app
 *  starts: signing in leaves this address. */
export function readScannerMark() {
  const url = new URL(window.location.href)
  const mark = url.searchParams.get("escaner")
  if (mark === null) return
  try {
    if (mark === "1") localStorage.setItem(MARK, "1")
    else if (mark === "0") localStorage.removeItem(MARK)
  } catch { /* storage is off: the permission alone decides */ }
  url.searchParams.delete("escaner")
  window.history.replaceState(window.history.state, "", url)
}

function marked(): boolean {
  try { return localStorage.getItem(MARK) === "1" } catch { return false }
}

interface State { available: boolean; scanning: boolean }
let state: State | null = null
const listeners = new Set<() => void>()

const now = () => (state ??= { available: deskPointer() && marked(), scanning: false })
function change(patch: Partial<State>) {
  state = { ...now(), ...patch }
  listeners.forEach((tell) => tell())
}
function subscribe(tell: () => void) {
  listeners.add(tell)
  return () => { listeners.delete(tell) }
}

/** The browser's answer on reaching this computer's programs; null: it does not ask for it. */
async function permission(): Promise<PermissionState | null> {
  try {
    return (await navigator.permissions.query({ name: "loopback-network" as PermissionName })).state
  } catch {
    return null
  }
}

function ask(path: string, wait: number, body?: object) {
  return fetch(PROGRAM + path, {
    method: body ? "POST" : "GET",
    headers: { "X-Kamra-Escaner": "1" },
    body: body && JSON.stringify(body),
    signal: AbortSignal.timeout(wait),
    targetAddressSpace: "loopback",
  } as RequestInit)
}

let looking = false
async function look() {
  if (looking || now().available || !deskPointer()) return
  looking = true
  try {
    if (await permission() !== "granted") return
    const r = await ask("/estado", 3000)
    if (r.ok && (await r.json())?.escaner === 1) change({ available: true })
  } catch {
    /* no program on this computer */
  } finally {
    looking = false
  }
}

function reason(motivo: unknown): string {
  switch (motivo) {
    case "ocupado":
      return translate("A scan is already running. Wait for it to finish.")
    case "sin_escaner":
      return translate("The scanner was not found. Check that the printer is on and connected.")
    case "cristal_vacio":
      return translate("There is no document on the glass. Place it face down and scan again.")
    default:
      return translate("The scan did not work. Try again; if it still fails, turn the printer off and on.")
  }
}

function toDataUrl(picture: Blob): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader()
    reader.onload = () => resolve(String(reader.result))
    reader.onerror = () => reject(reader.error)
    reader.readAsDataURL(picture)
  })
}

/** One scan at a time on the page. The picture is not redrawn here: that would
 *  cost it sharpness. */
async function scan(request: ScanRequest): Promise<Scan> {
  if (now().scanning) throw new ScanError(reason("ocupado"))
  change({ scanning: true })
  try {
    const r = await ask("/escanear", LONGEST_SCAN, request)
    if (!r.ok) throw new ScanError(reason((await r.json().catch(() => null))?.motivo))
    const picture = await r.blob()
    if (picture.type !== "image/jpeg") throw new ScanError(reason(null))
    return { data: await toDataUrl(picture), copied: !!r.headers.get("X-Kamra-Copia"),
      code: r.headers.get("X-Kamra-Hoja"), nombre: request.nombre }
  } catch (e) {
    if (e instanceof ScanError) throw e
    if ((e as Error)?.name === "TimeoutError") throw new ScanError(reason(null))
    const allowed = await permission()
    throw new ScanError(allowed === null || allowed === "granted"
      ? translate("The scanner program is not running on this computer. Restart it; meanwhile, scan with the icon on the desktop and use “Upload”.")
      : translate("The browser does not allow using the scanner. Click the icon to the left of the address, allow access to other apps on this device and reload the page."))
  } finally {
    change({ scanning: false })
  }
}

/** A scan already kept in Kamra, on its way to paper. */
export interface Print {
  code: string
  nombre: string
  /** how many times it has been asked for: the program prints each one once */
  times: number
  state: "printing" | "sent" | "failed"
  /** the program's reason, when it failed */
  motivo?: string
}
let prints: Print[] = []
const put = (code: string, print: Print | null) => {
  prints = !print ? prints.filter((p) => p.code !== code)
    : prints.some((p) => p.code === code) ? prints.map((p) => (p.code === code ? print : p)) : [...prints, print]
  listeners.forEach((tell) => tell())
}

async function sendToPrinter(print: Print) {
  put(print.code, print)
  let end: Partial<Print> = { state: "failed" }
  try {
    const r = await ask("/imprimir", LONGEST_PRINT, { codigo: print.code, vez: print.times })
    end = r.ok ? { state: "sent" } : { state: "failed", motivo: (await r.json().catch(() => null))?.motivo }
  } catch { /* the program stopped: said as any other failure */ }
  const ended = { ...print, ...end }
  // closed meanwhile: it comes back only to say it was not printed
  if (ended.state === "failed" || prints.includes(print)) put(print.code, ended)
  if (ended.state === "sent") setTimeout(() => { if (prints.includes(ended)) put(print.code, null) }, SENT_SHOWN)
}

/** Prints a scan. Only once it is kept in Kamra; nobody waits for it: how it goes is said by PrintNotice. */
export function printScan(s: Scan) {
  if (s.code && !prints.some((p) => p.code === s.code)) void sendToPrinter({ code: s.code, nombre: s.nombre, times: 1, state: "printing" })
}
export function printAgain(p: Print) {
  if (prints.includes(p) && p.state !== "printing") void sendToPrinter({ code: p.code, nombre: p.nombre, times: p.times + 1, state: "printing" })
}
export const dismissPrint = (p: Print) => put(p.code, null)
export const usePrints = () => useSyncExternalStore(subscribe, () => prints)

/** The scan button's words. */
export function scanLabel(scanning: boolean, onFile: boolean): string {
  if (scanning) return translate("Scanning… Do not lift the lid.")
  return onFile ? translate("Scan again") : translate("Scan")
}

/** After saving a scan whose copy the computer could not keep; null when it did. */
export const copyNotice = (s: Scan) => (s.copied ? null
  : translate("The picture was saved in Kamra, but its copy could not be saved on this computer."))

/** `desk`: a computer, so no camera for documents (the guest's photo keeps it). `available`: it has the scanner. `scanning`:
 *  a scan is running somewhere on the page. A scan whose screen was closed meanwhile is dropped: nothing is saved. */
export function useDeskScanner() {
  const s = useSyncExternalStore(subscribe, now)
  const open = useRef(false)
  useEffect(() => {
    open.current = true
    void look()
    return () => { open.current = false }
  }, [])
  const own = useCallback(async (request: ScanRequest) => {
    const picture = await scan(request)
    if (!open.current) throw new ScanError("")
    return picture
  }, [])
  return { desk: deskPointer(), ...s, scan: own }
}
