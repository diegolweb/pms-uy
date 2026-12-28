/*  Take a picture with the device camera: the guest's photo at the desk, or
    a shot of an ID. Opens the camera only while this is on screen and stops
    it on close. When there is no camera, or the browser refuses it, it says
    why in plain words, lets the desk try again and, where the caller can,
    upload a file instead. Hands back a JPEG data URL.

    frame="document" is for an ID on a phone or a tablet (the desk's computer
    scans or uploads it, lib/deskScanner; there only the guest's photo is taken
    here): it asks for 1080p,
    draws a frame to place the document in, and keeps only that frame (plus a
    small margin) so what the preview shows is exactly what gets saved, with
    none of the front desk behind it. The picture is never mirrored, so the
    document reads the right way round. */

import { useEffect, useRef, useState } from "react"
import { Camera, RefreshCw, SwitchCamera, Upload, X } from "lucide-react"
import { useT, t as translate } from "../lib/i18n"
import { deskPointer } from "../lib/deskScanner"
import { Button } from "./ui/button"

/** The desk's chosen camera when the computer has more than one. Only a
 *  device id: nothing about the guest. */
const DEVICE_KEY = "kamra.camera.device"

/** Between an ID-1 card (1.586) and a passport page (~1.42). */
const DOC_RATIO = 1.5
/** The frame takes 80% of the picture's width, or of its height if that is
 *  what runs out first. */
const DOC_SHARE = 0.8
/** What is kept around the frame, per side, as a share of the frame. */
const DOC_MARGIN = 0.06
const DOC_MAX_EDGE = 1600

type Problem = "insecure" | "denied" | "none" | "busy" | "other"
type Box = { x: number; y: number; w: number; h: number }

/** The frame, in the video's own pixels. */
function docFrame(w: number, h: number): Box {
  let fw = w * DOC_SHARE
  let fh = fw / DOC_RATIO
  if (fh > h * DOC_SHARE) {
    fh = h * DOC_SHARE
    fw = fh * DOC_RATIO
  }
  return { x: (w - fw) / 2, y: (h - fh) / 2, w: fw, h: fh }
}

/** What is saved: the frame and its margin, kept inside the picture. */
function docCrop(w: number, h: number): Box {
  const f = docFrame(w, h)
  const mx = f.w * DOC_MARGIN
  const my = f.h * DOC_MARGIN
  const x = Math.max(0, f.x - mx)
  const y = Math.max(0, f.y - my)
  return { x, y, w: Math.min(w, f.x + f.w + mx) - x, h: Math.min(h, f.y + f.h + my) - y }
}

function savedDevice(): string | null {
  try { return localStorage.getItem(DEVICE_KEY) } catch { return null }
}

function saveDevice(id: string | null) {
  try {
    if (id) localStorage.setItem(DEVICE_KEY, id)
    else localStorage.removeItem(DEVICE_KEY)
  } catch { /* private mode: the choice lasts this visit */ }
}

function classify(e: unknown): Problem {
  const name = (e as { name?: string } | null)?.name
  if (name === "NotAllowedError" || name === "SecurityError") return "denied"
  if (name === "NotFoundError" || name === "OverconstrainedError") return "none"
  if (name === "NotReadableError") return "busy"
  return "other"
}

function problemText(p: Problem, desk: boolean): string {
  switch (p) {
    case "insecure":
      return translate("This browser cannot use a camera here. Upload a picture instead.")
    case "denied":
      return translate("The browser has no permission to use the camera. Allow it from the icon in the address bar and try again, or upload a file.")
    case "none":
      return desk
        ? translate("No camera was found on this computer. Upload a file instead.")
        : translate("No camera, or the browser blocked it. Allow the camera, or upload a picture instead.")
    case "busy":
      return translate("Another program is using the camera (a video call, for example). Close it and try again.")
    default:
      return translate("No camera, or the browser blocked it. Allow the camera, or upload a picture instead.")
  }
}

function constraints(doc: boolean, desk: boolean, facing: "user" | "environment", device: string | null): MediaStreamConstraints {
  const video: MediaTrackConstraints = doc
    ? {
        width: { ideal: 1920 },
        height: { ideal: 1080 },
        // Honoured where the camera can; ignored, with no error, where not.
        advanced: [{ focusMode: "continuous" } as MediaTrackConstraintSet],
      }
    : { width: { ideal: 1280 } }
  if (desk && device) video.deviceId = { exact: device }
  else video.facingMode = facing
  return { video, audio: false }
}

const pct = (part: number, whole: number) => `${(part / whole) * 100}%`

export default function CameraCapture({ title, facing = "user", frame, onUse, onClose, onUpload }: {
  title: string
  /** "user" for a face, "environment" for a document on a tablet or phone */
  facing?: "user" | "environment"
  /** "document": the frame to place an ID in, and only the frame is kept */
  frame?: "document"
  onUse: (dataUrl: string) => void
  onClose: () => void
  /** Where the caller can take a file: an "Upload" button when the camera fails. */
  onUpload?: () => void
}) {
  const { t } = useT()
  const doc = frame === "document"
  const [desk] = useState(deskPointer)
  const video = useRef<HTMLVideoElement>(null)
  const [mode, setMode] = useState(facing)
  const [device, setDevice] = useState<string | null>(() => (deskPointer() ? savedDevice() : null))
  const [current, setCurrent] = useState<string | null>(null)
  const [cameras, setCameras] = useState<MediaDeviceInfo[]>([])
  const [dims, setDims] = useState<{ w: number; h: number } | null>(null)
  const [shot, setShot] = useState<string | null>(null)
  const [problem, setProblem] = useState<Problem | null>(null)
  const [attempt, setAttempt] = useState(0)

  useEffect(() => {
    if (shot) return
    let stream: MediaStream | null = null
    let gone = false
    const media = navigator.mediaDevices
    if (!media?.getUserMedia) {
      setProblem("insecure")
      return
    }
    const open = (id: string | null) => media.getUserMedia(constraints(doc, desk, mode, id))
    open(device)
      .catch((e: unknown) => {
        // The camera chosen last time is gone: the computer's default one.
        if (device && classify(e) === "none") {
          saveDevice(null)
          return open(null)
        }
        throw e
      })
      .then((s) => {
        if (gone) { s.getTracks().forEach((tr) => tr.stop()); return }
        stream = s
        setProblem(null)
        setCurrent(s.getVideoTracks()[0]?.getSettings().deviceId ?? null)
        if (video.current) { video.current.srcObject = s; void video.current.play() }
        // Labels only come after the permission, so the list is read now.
        if (desk && media.enumerateDevices)
          media.enumerateDevices()
            .then((list) => { if (!gone) setCameras(list.filter((d) => d.kind === "videoinput" && d.deviceId)) })
            .catch(() => {})
      })
      .catch((e: unknown) => { if (!gone) setProblem(classify(e)) })
    return () => { gone = true; stream?.getTracks().forEach((tr) => tr.stop()) }
  }, [mode, device, shot, attempt, doc, desk])

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => { if (e.key === "Escape") onClose() }
    window.addEventListener("keydown", onKey)
    return () => window.removeEventListener("keydown", onKey)
  }, [onClose])

  function measure() {
    const v = video.current
    if (v?.videoWidth && v.videoHeight) setDims({ w: v.videoWidth, h: v.videoHeight })
  }

  function choose(id: string) {
    saveDevice(id)
    setDims(null)
    setDevice(id)
  }

  function retry() {
    setProblem(null)
    setDims(null)
    setAttempt((a) => a + 1)
  }

  function capture() {
    const v = video.current
    if (!v || !v.videoWidth) return
    const c = document.createElement("canvas")
    const ctx = c.getContext("2d")
    if (!ctx) return
    if (doc) {
      const k = docCrop(v.videoWidth, v.videoHeight)
      // The camera's own pixels, never enlarged.
      const scale = Math.min(1, DOC_MAX_EDGE / Math.max(k.w, k.h))
      c.width = Math.round(k.w * scale)
      c.height = Math.round(k.h * scale)
      ctx.drawImage(v, k.x, k.y, k.w, k.h, 0, 0, c.width, c.height)
    } else {
      c.width = v.videoWidth
      c.height = v.videoHeight
      ctx.drawImage(v, 0, 0)
    }
    setShot(c.toDataURL("image/jpeg", 0.9))
  }

  const box = doc && dims ? docFrame(dims.w, dims.h) : null

  return (
    <div className="fixed inset-0 z-[70] flex items-end justify-center p-3 sm:items-center" role="dialog" aria-modal="true" aria-label={translate(title)}>
      <div className="absolute inset-0 bg-black/50" onClick={onClose} aria-hidden />
      <div className={`relative z-10 w-full max-w-lg overflow-hidden rounded-2xl bg-white shadow-2xl${doc ? " sm:max-w-3xl" : ""}`}>
        <div className="flex items-center justify-between border-b border-zinc-100 px-4 py-3">
          <h2 className="text-sm font-semibold text-zinc-800">{translate(title)}</h2>
          <button type="button" onClick={onClose} aria-label={t("Close")}
            className="rounded-lg p-1.5 text-zinc-400 hover:bg-zinc-100 hover:text-zinc-700">
            <X className="size-5" />
          </button>
        </div>
        <div className="bg-zinc-900">
          {shot ? (
            <img src={shot} alt={t("Captured picture")} className={`mx-auto w-full object-contain ${doc ? "max-h-[70vh]" : "max-h-[60vh]"}`} />
          ) : problem ? (
            <p className="px-4 py-16 text-center text-sm text-zinc-200">{problemText(problem, desk)}</p>
          ) : (
            // Sized to the video's own proportions (no bands), so the frame's
            // percentages are percentages of the camera's pixels.
            <div className="relative mx-auto overflow-hidden"
              style={dims ? { aspectRatio: `${dims.w} / ${dims.h}`, width: `min(100%, calc(60vh * ${dims.w / dims.h}))` } : undefined}>
              <video ref={video} playsInline muted onLoadedMetadata={measure} onResize={measure}
                className={dims ? "absolute inset-0 size-full" : "mx-auto max-h-[60vh] w-full object-contain"} />
              {box && dims && (
                <div aria-hidden className="pointer-events-none absolute rounded-lg border-2 border-white/90"
                  style={{
                    left: pct(box.x, dims.w), top: pct(box.y, dims.h),
                    width: pct(box.w, dims.w), height: pct(box.h, dims.h),
                    boxShadow: "0 0 0 9999px rgba(0, 0, 0, 0.5)",
                  }} />
              )}
            </div>
          )}
        </div>
        {doc && !shot && !problem && (
          <p className="px-4 pt-3 text-center text-sm text-zinc-600">
            {t("Place the document inside the frame and bring it closer until it fills it")}
          </p>
        )}
        <div className="flex flex-wrap items-center justify-between gap-2 px-4 py-3">
          {shot ? (
            <>
              <Button variant="outline" onClick={() => setShot(null)}>
                <RefreshCw className="size-4" />{t("Retake")}
              </Button>
              <Button onClick={() => onUse(shot)}>{doc ? t("Save photo") : t("Use this picture")}</Button>
            </>
          ) : problem ? (
            <>
              <Button variant="outline" onClick={retry}>
                <RefreshCw className="size-4" />{t("Try again")}
              </Button>
              {onUpload && (
                <Button onClick={onUpload}>
                  <Upload className="size-4" />{t("Upload")}
                </Button>
              )}
            </>
          ) : (
            <>
              {desk ? (
                cameras.length > 1 ? (
                  <select value={current ?? ""} onChange={(e) => choose(e.target.value)}
                    aria-label={t("Camera")} title={t("Camera")}
                    className="h-9 max-w-[16rem] truncate rounded-lg border border-zinc-300 bg-white px-2 text-sm text-zinc-700">
                    {cameras.map((c, i) => (
                      <option key={c.deviceId} value={c.deviceId}>{c.label || t("Camera {n}", { n: i + 1 })}</option>
                    ))}
                  </select>
                ) : <span />
              ) : (
                <Button variant="outline"
                  onClick={() => setMode((m) => (m === "user" ? "environment" : "user"))}
                  title={t("Switch between the front and back camera")}>
                  <SwitchCamera className="size-4" />{t("Switch camera")}
                </Button>
              )}
              <Button disabled={!dims && doc} onClick={capture}>
                <Camera className="size-4" />{t("Take picture")}
              </Button>
            </>
          )}
        </div>
      </div>
    </div>
  )
}
