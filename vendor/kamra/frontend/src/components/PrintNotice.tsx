/*  How the printing of a document just scanned goes: it is already kept in
    Kamra, so nothing here stops the desk (lib/deskScanner, printScan). */

import { Check, Loader2, Printer, TriangleAlert, X } from "lucide-react"
import { dismissPrint, printAgain, type Print } from "../lib/deskScanner"
import { useT } from "../lib/i18n"

export default function PrintNotice({ print }: { print: Print }) {
  const { t } = useT()
  const failed = print.state === "failed"
  const why = () => {
    switch (print.motivo) {
      case "sin_papel": return t("The printer is out of paper.")
      case "apagada": return t("Check that the printer is on and connected.")
      case "parada": return t("The printer is paused on this computer: resume it in the printer settings.")
      case "sin_impresora": return t("This computer has no printer set up.")
      case "varias_impresoras": return t("This computer has several printers: set one as the default in the printer settings.")
      case "caducado": return t("Too much time has passed: to print it, scan it again.")
      default: return t("Check the printer and print again.")
    }
  }
  return (
    <div role="status"
      className={`pointer-events-auto flex items-start gap-2 rounded-xl border bg-white px-3 py-2.5 text-sm text-zinc-800 shadow-lg ${failed ? "border-amber-300" : "border-emerald-200"}`}>
      {failed ? <TriangleAlert className="mt-0.5 size-4 shrink-0 text-amber-600" aria-hidden />
        : print.state === "sent" ? <Check className="mt-0.5 size-4 shrink-0 text-emerald-600" aria-hidden />
          : <Loader2 className="mt-0.5 size-4 shrink-0 animate-spin text-emerald-600" aria-hidden />}
      <div className="min-w-0 flex-1">
        {print.nombre && <div className="truncate text-xs text-zinc-500">{print.nombre}</div>}
        <div>{failed ? t("Saved, but it was not printed.") : print.state === "sent" ? t("Saved and sent to the printer.") : t("Saved. Printing now.")}</div>
        {failed && <div className="mt-0.5 text-xs text-zinc-600">{why()}</div>}
        {print.state !== "printing" && print.motivo !== "caducado" && (
          <button type="button" onClick={() => printAgain(print)}
            className="mt-1 inline-flex items-center gap-1 text-xs font-medium text-brand-700 hover:underline">
            <Printer className="size-3.5" aria-hidden />{t("Print again")}
          </button>
        )}
      </div>
      <button type="button" onClick={() => dismissPrint(print)} aria-label={t("Dismiss")}
        className="rounded p-0.5 text-zinc-400 hover:bg-zinc-100 hover:text-zinc-700">
        <X className="size-4" />
      </button>
    </div>
  )
}
