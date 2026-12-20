/*  StepFlow: the one guided-procedure pattern for desk flows (check-out,
    check-in, ...). A stepper header (step names with done / skipped /
    needed / blocked state), the caller's body, and a footer with Back,
    Skip (optional steps only) and Continue.

    Two ways to use it:
    - inside a Sheet: put <StepFlowHeader> at the top of the body and
      <StepFlowFooter> in the Sheet's `footer` prop (the footer stays pinned);
    - standalone: <StepFlow> renders header, body and footer together.

    `useStepFlow(steps)` keeps the current step and moves between the
    visible ones; hidden steps (not needed for this case) are never shown.
    Strings shown here are the caller's, already translated, plus the
    footer labels, which go through t(). Works from phone width up: when
    the steps do not fit with their names, the header leaves the names of
    the other steps out rather than wrapping or scrolling (StepFit). */

import { Fragment, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from "react"
import { ArrowLeft, Check, Minus, TriangleAlert } from "lucide-react"
import { useT, t as translate } from "../lib/i18n"
import { cn } from "../lib/utils"
import { Button } from "./ui/button"


export type StepStatus = "todo" | "current" | "done" | "skipped" | "blocked"

export interface FlowStep {
  /** Stable key, e.g. "settle". */
  key: string
  /** Translated label shown in the header. */
  label: string
  /** Done / skipped / blocked; "todo" when omitted. The current step is
   *  drawn as current whatever its status. */
  status?: Exclude<StepStatus, "current">
  /** Optional steps get a Skip button. */
  optional?: boolean
  /** Not needed for this case: left out of the header and navigation. */
  hidden?: boolean
}

/** Current-step state over the visible steps. */
export function useStepFlow(steps: FlowStep[], initial?: string) {
  const visible = useMemo(() => steps.filter((s) => !s.hidden), [steps])
  const [current, setCurrent] = useState<string>(initial ?? visible[0]?.key ?? "")
  // a step that became hidden (its work is done) hands over to the next one
  useEffect(() => {
    if (!visible.length) return
    if (!visible.some((s) => s.key === current)) {
      const order = steps.map((s) => s.key)
      const at = order.indexOf(current)
      const next = visible.find((s) => order.indexOf(s.key) > at) ?? visible[visible.length - 1]
      setCurrent(next.key)
    }
  }, [visible, steps, current])
  const index = Math.max(0, visible.findIndex((s) => s.key === current))
  const next = useCallback(() => {
    const n = visible[index + 1]
    if (n) setCurrent(n.key)
  }, [visible, index])
  const back = useCallback(() => {
    const p = visible[index - 1]
    if (p) setCurrent(p.key)
  }, [visible, index])
  return {
    visible,
    current: visible[index]?.key ?? current,
    step: visible[index] as FlowStep | undefined,
    index,
    isFirst: index === 0,
    isLast: index === visible.length - 1,
    goTo: setCurrent,
    next,
    back,
  }
}

/** How much of the step row fits in its box (HR-564c, measured in the painted width):
 *  - "names": every step with its number and name;
 *  - "current": the current step with its name, the others with their number only (their name in
 *    `title` and `aria-label`);
 *  - "numbers": even that is too wide (long check-in step names on a phone): numbers only, and the
 *    current step's name on its own line under the row. */
type StepFit = "names" | "current" | "numbers"

function pillClass(status: StepStatus, bare: boolean) {
  return cn(
    "flex items-center gap-1.5 whitespace-nowrap rounded-full border py-1 text-xs font-medium",
    bare ? "px-1" : "px-2.5",
    status === "current" && "border-brand-500 bg-brand-50 text-brand-800",
    status === "done" && "border-emerald-200 bg-emerald-50 text-emerald-800",
    status === "skipped" && "border-zinc-200 bg-zinc-50 text-zinc-400",
    status === "blocked" && "border-rose-200 bg-rose-50 text-rose-800",
    status === "todo" && "border-zinc-200 text-zinc-500",
  )
}

function StepMark(props: { status: StepStatus; n: number }) {
  const { status } = props
  return (
    <span
      aria-hidden
      className={cn(
        "flex size-4 items-center justify-center rounded-full text-[10px] font-semibold",
        status === "current" && "bg-brand-600 text-white",
        status === "done" && "bg-emerald-500 text-white",
        status === "skipped" && "bg-zinc-200 text-zinc-500",
        status === "blocked" && "bg-rose-500 text-white",
        status === "todo" && "bg-zinc-100 text-zinc-500",
      )}
    >
      {status === "done" ? (
        <Check className="size-3" />
      ) : status === "skipped" ? (
        <Minus className="size-3" />
      ) : status === "blocked" ? (
        <TriangleAlert className="size-2.5" />
      ) : (
        props.n
      )}
    </span>
  )
}

export function StepFlowHeader(props: {
  steps: FlowStep[]
  current: string
  /** Lets the desk jump back to a step; return false to refuse. */
  onSelect?: (key: string) => void
  className?: string
}) {
  const { t } = useT()
  const visible = props.steps.filter((s) => !s.hidden)
  const rows = visible.map((s, i) => {
    const isCurrent = s.key === props.current
    const status: StepStatus = isCurrent ? "current" : s.status ?? "todo"
    const state = status === "done" ? t("done") : status === "skipped" ? t("skipped")
      : status === "blocked" ? t("needs attention") : ""
    return { s, i, isCurrent, status, state, label: translate(s.label) }
  })
  const box = useRef<HTMLElement>(null)
  const allNamed = useRef<HTMLOListElement>(null)
  const currentNamed = useRef<HTMLOListElement>(null)
  const [fit, setFit] = useState<StepFit>("names")
  // two invisible copies of the row, one with every name and the narrowest lines, one with only the
  // current step's name: the row takes the first that fits in its box, measured again whenever the box
  // or either copy changes width (a resize, another language, another current step, the font loading)
  const measure = useCallback(() => {
    const nav = box.current
    if (!nav) return
    const needs = (ol: HTMLElement | null) => Math.ceil((ol?.getBoundingClientRect().width ?? 0) - 0.01)
    const room = nav.clientWidth
    setFit(needs(allNamed.current) <= room ? "names" : needs(currentNamed.current) <= room ? "current" : "numbers")
  }, [])
  useLayoutEffect(() => {
    const nav = box.current
    if (!nav || typeof ResizeObserver === "undefined") return
    const watch = new ResizeObserver(measure)
    for (const el of [nav, allNamed.current, currentNamed.current]) if (el) watch.observe(el)
    return () => watch.disconnect()
  }, [measure])
  // the observer's answer is painted a frame late: another current step or other names (a new language)
  // are measured here too, before the paint, so the old level never shows for a frame. The fit is not
  // among the deps, so setting it does not measure again; any other width change is still the observer's
  const names = rows.map((r) => r.label).join("\n")
  useLayoutEffect(measure, [measure, props.current, names])
  // a box narrower than the numbers alone still scrolls; the current step is then brought into view
  useEffect(() => {
    const nav = box.current
    const step = nav?.querySelector<HTMLElement>('[aria-current="step"]')
    if (!nav || !step || nav.scrollWidth <= nav.clientWidth) return
    const n = nav.getBoundingClientRect(), b = step.getBoundingClientRect()
    if (b.left < n.left) nav.scrollLeft -= n.left - b.left + 4
    else if (b.right > n.right) nav.scrollLeft += b.right - n.right + 4
  }, [fit, props.current])
  const current = rows.find((r) => r.isCurrent)
  return (
    <nav ref={box} aria-label={t("Steps")} className={cn("-mx-1 overflow-x-auto pb-1", props.className)}>
      {/* the steps never shrink nor break; the lines between them do, from 20 px down to 8 (4 once names
          are left out), so six check-out steps fit with their names in the 813 px of the check-out at 1280;
          narrower, the row leaves names out as above (HR-564c) */}
      <ol className={cn("flex items-center px-1", fit === "names" ? "gap-1" : "gap-0.5")}>
        {rows.map(({ s, i, isCurrent, status, state, label }) => {
          const named = fit === "names" || (fit === "current" && isCurrent)
          return (
            <Fragment key={s.key}>
              {i > 0 && (
                <li aria-hidden className={cn("h-px max-w-3 flex-1 bg-zinc-200 sm:max-w-5", fit === "names" ? "min-w-2" : "min-w-1")} />
              )}
              <li className="shrink-0">
                <button
                  type="button"
                  disabled={!props.onSelect}
                  onClick={() => props.onSelect?.(s.key)}
                  aria-current={isCurrent ? "step" : undefined}
                  title={named ? undefined : label}
                  aria-label={named ? undefined : state ? `${label}, ${state}` : label}
                  className={pillClass(status, !named)}
                >
                  <StepMark status={status} n={i + 1} />
                  {named && label}
                  {named && <span className="sr-only">{state}</span>}
                </button>
              </li>
            </Fragment>
          )
        })}
      </ol>
      {fit === "numbers" && current && (
        <p aria-hidden className="mt-1 px-1 text-xs font-medium text-brand-800">{current.label}</p>
      )}
      <div aria-hidden className="invisible relative h-0 overflow-hidden">
        <ol ref={allNamed} className="absolute start-0 top-0 flex w-max items-center gap-1 px-1">
          {rows.map(({ s, i, status, label }) => (
            <Fragment key={s.key}>
              {i > 0 && <li className="w-2 shrink-0" />}
              <li className={pillClass(status, false)}><StepMark status={status} n={i + 1} />{label}</li>
            </Fragment>
          ))}
        </ol>
        <ol ref={currentNamed} className="absolute start-0 top-0 flex w-max items-center gap-0.5 px-1">
          {rows.map(({ s, i, isCurrent, status, label }) => (
            <Fragment key={s.key}>
              {i > 0 && <li className="w-1 shrink-0" />}
              <li className={pillClass(status, !isCurrent)}><StepMark status={status} n={i + 1} />{isCurrent && label}</li>
            </Fragment>
          ))}
        </ol>
      </div>
    </nav>
  )
}

/** Wizard buttons are pressed many times a shift, often on a tablet:
 *  bigger than the app's default. */
const BIG = "h-11 min-w-24 px-5 text-base"

export function StepFlowFooter(props: {
  /** Left-hand slot, e.g. a Cancel button. */
  start?: ReactNode
  /** Shown above the buttons, in red: the last server refusal. */
  error?: string | null
  onBack?: () => void
  /** Only shown when given: pass it for optional steps. */
  onSkip?: () => void
  onContinue?: () => void
  continueLabel?: string
  continueDisabled?: boolean
  /** Why Continue is disabled, shown next to it, so a greyed-out button
   *  never leaves the desk guessing. */
  disabledReason?: string
  busy?: boolean
}) {
  const { t } = useT()
  return (
    <div className="flex w-full flex-col gap-2">
      {props.error ? (
        <p role="alert" className="rounded-lg bg-rose-50 px-3 py-2 text-sm text-rose-700">
          {translate(props.error)}
        </p>
      ) : null}
      {props.continueDisabled && props.disabledReason && !props.busy ? (
        <p className="text-end text-xs text-zinc-500" data-testid="disabled-reason">
          {translate(props.disabledReason)}
        </p>
      ) : null}
      <div className="flex flex-wrap items-center gap-2">
        {props.start}
        <div className="ms-auto flex flex-wrap items-center justify-end gap-2">
          {props.onBack && (
            <Button variant="outline" className={BIG} disabled={props.busy} onClick={props.onBack}>
              <ArrowLeft className="size-4" aria-hidden />{t("Back")}
            </Button>
          )}
          {props.onSkip && (
            <Button variant="ghost" className={BIG} disabled={props.busy} onClick={props.onSkip}>
              {t("Skip")}
            </Button>
          )}
          {props.onContinue && (
            <Button className={BIG} disabled={props.busy || props.continueDisabled} onClick={props.onContinue}>
              {props.continueLabel ?? t("Continue")}
            </Button>
          )}
        </div>
      </div>
    </div>
  )
}

/** Header, body and footer together, for a surface without its own footer. */
export function StepFlow(
  props: {
    steps: FlowStep[]
    current: string
    onSelect?: (key: string) => void
    children: ReactNode
  } & Parameters<typeof StepFlowFooter>[0],
) {
  const { steps, current, onSelect, children, ...footer } = props
  return (
    <div className="flex flex-col gap-4">
      <StepFlowHeader steps={steps} current={current} onSelect={onSelect} />
      <div>{children}</div>
      <div className="border-t border-zinc-100 pt-3">
        <StepFlowFooter {...footer} />
      </div>
    </div>
  )
}
