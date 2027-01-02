import { lazy, Suspense } from "react"
import ErrorBoundary from "./ErrorBoundary"
import { Sheet } from "./ui/sheet"
import { useT } from "../lib/i18n"
import { useEscapeLayer } from "../lib/escapeLayer"
import { changedHere } from "../lib/realtime"
import type { OpenReservation } from "../lib/reservationLayer"

const ReservationDetail = lazy(() => import("../screens/ReservationDetail"))

/** A booking's panel, the one of Reservations, over whatever screen it was opened from (lib/reservationLayer). */
export default function ReservationLayer({ name, close }: OpenReservation) {
  const { t } = useT()
  // Escape is this panel's, not the one's that may be open under it
  useEscapeLayer(close)
  return (
    <Sheet wide title={name} onClose={close}>
      <ErrorBoundary>
        <Suspense fallback={<p className="text-sm text-zinc-400">{t("Loading…")}</p>}>
          <ReservationDetail key={name} row={{ name }} reload={changedHere} onClose={close} />
        </Suspense>
      </ErrorBoundary>
    </Sheet>
  )
}
