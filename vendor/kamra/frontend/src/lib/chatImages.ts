/* A picture for a guest, made ready in the browser before it goes out from the
   inboxes (WhatsApp and the platforms): one format that every one of them takes.
   The server makes its own again and trusts nothing that arrives from here. */

const MAX_EDGE = 2048
const QUALITY = 0.85

/** The picture as a JPEG data URL: upright, on white where it is see-through,
 *  2,048 px at most. Rejects what this browser cannot open (an iPhone's HEIC). */
export function toChatImage(file: File): Promise<string> {
  const made = turn.then(() => make(file))
  turn = made.catch(() => {})
  return made
}

// one at a time: five of a 48-megapixel phone opened at once took 1 GB
let turn: Promise<unknown> = Promise.resolve()

async function make(file: File): Promise<string> {
  const bitmap = await createImageBitmap(file, { imageOrientation: "from-image" })
  const scale = Math.min(1, MAX_EDGE / Math.max(bitmap.width, bitmap.height))
  const canvas = document.createElement("canvas")
  canvas.width = Math.max(1, Math.round(bitmap.width * scale))
  canvas.height = Math.max(1, Math.round(bitmap.height * scale))
  const ctx = canvas.getContext("2d")
  if (!ctx) throw new Error("no canvas")
  ctx.fillStyle = "#fff"
  ctx.fillRect(0, 0, canvas.width, canvas.height)
  ctx.imageSmoothingQuality = "high"
  ctx.drawImage(bitmap, 0, 0, canvas.width, canvas.height)
  bitmap.close?.()
  const data = canvas.toDataURL("image/jpeg", QUALITY)
  if (!data.startsWith("data:image/jpeg")) throw new Error("no picture")
  return data
}
