/*  "Resend payment confirmation" (HR-476): emails the guest on the booking,
    once more, the confirmation of the last payment they made
    (kamra.payment_receipt.email_payment_receipt). On only when the booking is
    paid in full and the guest paid something and has an email - the server
    says so and why not (kamra.payment_receipt.payment_receipt_recipient); the
    reason stays in view while it is off. Never sent on opening the booking:
    only on a click. It stays on after sending: the server holds back a double
    click and caps the sends. `paid` and `due` re-ask when the money moves. */

import { useEffect, useRef, useState } from "react"
import { Check, MailCheck } from "lucide-react"
import { call } from "../lib/api"
import { serverError } from "../lib/resource"
import { useT, t as translate } from "../lib/i18n"
import { Button } from "./ui/button"

export default function PaymentReceiptButton(props: { reservation: string; paid: number; due: number }) {
  const { t } = useT()
  const [to, setTo] = useState<string | null | undefined>(undefined)
  const [reason, setReason] = useState<string | null>(null)
  const [sentTo, setSentTo] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const sending = useRef(false)

  useEffect(() => {
    let live = true
    setSentTo(null)
    setError(null)
    call<{ email: string | null; reason: string | null }>("kamra.payment_receipt.payment_receipt_recipient", {
      reservation: props.reservation,
    }).then(
      (r) => {
        if (!live) return
        setTo(r.email || null)
        setReason(r.reason || null)
      },
      (e) => {
        if (!live) return
        setTo(null)
        setReason(null)
        setError(serverError(e))
      },
    )
    return () => {
      live = false
    }
  }, [props.reservation, props.paid, props.due])

  async function send() {
    if (sending.current) return // a second click while it sends never sends it twice
    sending.current = true
    setBusy(true)
    setError(null)
    try {
      const r = await call<{ sent_to: string }>("kamra.payment_receipt.email_payment_receipt", {
        reservation: props.reservation,
      })
      setSentTo(r.sent_to)
    } catch (e) {
      setError(serverError(e))
    } finally {
      sending.current = false
      setBusy(false)
    }
  }

  const note = error
    ? translate(error)
    : sentTo
      ? t("Sent to {email}", { email: sentTo })
      : reason
        ? translate(reason)
        : null
  return (
    <>
      <Button
        variant="outline"
        data-testid="resend-payment-confirmation"
        disabled={busy || !to}
        title={to ? t("Send to {email}", { email: to }) : (note ?? undefined)}
        onClick={send}
      >
        {sentTo ? <Check className="size-4" aria-hidden /> : <MailCheck className="size-4" aria-hidden />}
        {busy ? t("Sending…") : t("Resend payment confirmation")}
      </Button>
      {note && (
        <p
          role={error ? "alert" : "status"}
          className={
            "order-last basis-full text-xs " + (error ? "text-rose-700" : sentTo ? "text-emerald-700" : "text-zinc-500")
          }
        >
          {note}
        </p>
      )}
    </>
  )
}
