import { useEffect, useState } from "react"

import {
  getCurrentProperty,
  getNonRefundableOffer,
  setNonRefundableOffer,
  type NonRefundableOffer,
} from "../lib/api"
import { serverError } from "../lib/resource"
import { Button } from "./ui/button"
import { t as translate, useUILanguage } from "../lib/i18n"

const inputCls =
  "w-full rounded-lg border border-zinc-300 bg-white px-3 py-1.5 text-sm " +
  "focus:outline-2 focus:outline-offset-1 focus:outline-brand-600 " +
  "disabled:bg-zinc-50 disabled:text-zinc-400"

/** The website's non-refundable rate (NR-2), on top of the Rate Plans list (68M): its own Rate Plan,
 *  saved on its own. `reload` repaints the list once saved (the plan appears or changes state there);
 *  `changed` moves when a plan is saved or deleted from the list, so the box reads the offer again. */
export default function NonRefundableRate({ reload, changed }: { reload?: () => void; changed?: number }) {
  useUILanguage()
  const property = getCurrentProperty()
  const [offer, setOffer] = useState<NonRefundableOffer | null>(null)
  const [loaded, setLoaded] = useState<NonRefundableOffer | null>(null)
  const [busy, setBusy] = useState(false)
  const [state, setState] = useState<"idle" | "saved" | string>("idle")

  useEffect(() => {
    let live = true
    setState("idle")
    getNonRefundableOffer(property)
      .then((o) => {
        if (!live) return
        setOffer(o)
        setLoaded(o)
      })
      .catch((e) => live && setState(serverError(e)))
    return () => {
      live = false
    }
  }, [property, changed])

  const dirty =
    !!offer && !!loaded && (offer.offered !== loaded.offered || offer.discount_pct !== loaded.discount_pct)
  const valid = !!offer && (!offer.offered || (offer.discount_pct > 0 && offer.discount_pct <= 90))

  async function save() {
    if (!offer) return
    setBusy(true)
    setState("idle")
    try {
      const saved = await setNonRefundableOffer(property, offer.offered, offer.discount_pct)
      setOffer(saved)
      setLoaded(saved)
      setState("saved")
      reload?.()
    } catch (e) {
      setState(serverError(e))
    } finally {
      setBusy(false)
    }
  }

  const edit = (patch: Partial<NonRefundableOffer>) => {
    setState("idle")
    setOffer((o) => (o ? { ...o, ...patch } : o))
  }

  return (
    <div className="mb-4 space-y-3 rounded-lg border border-zinc-200 p-4">
      <label className="flex items-center gap-2 text-sm font-medium text-zinc-700">
        <input
          type="checkbox"
          className="size-4 rounded accent-brand-600"
          disabled={!offer || busy}
          checked={!!offer?.offered}
          onChange={(e) => edit({ offered: e.target.checked })}
        />
        {translate("Offer a non-refundable rate on the website")}
      </label>
      <label className="block max-w-xs">
        <span className="mb-1 block text-sm font-medium text-zinc-600">{translate("Discount (%)")}</span>
        <input
          type="number"
          min={1}
          max={90}
          className={inputCls}
          disabled={!offer?.offered || busy}
          value={offer?.discount_pct ?? ""}
          onChange={(e) => edit({ discount_pct: Number(e.target.value) })}
        />
      </label>
      <p className="text-xs text-zinc-500">
        {translate(
          "Guests who choose it pay in full when booking and get no refund if they cancel. Website and front desk only: it is never sent to your channels.",
        )}
      </p>
      <div className="flex flex-wrap items-center gap-3">
        <Button disabled={busy || !dirty || !valid} onClick={save}>
          {busy ? translate("Saving…") : translate("Save")}
        </Button>
        {state === "saved" && (
          <span className="text-sm font-medium text-emerald-600">{translate("Settings Saved Successfully")}</span>
        )}
        {state !== "idle" && state !== "saved" && (
          <span className="text-sm font-medium text-rose-600">{translate(state)}</span>
        )}
      </div>
    </div>
  )
}
