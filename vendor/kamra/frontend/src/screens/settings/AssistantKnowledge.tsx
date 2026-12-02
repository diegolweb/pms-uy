import { useCallback, useEffect, useMemo, useState } from "react"
import { Check, Plus, RotateCcw, Save, Trash2, X } from "lucide-react"

import { Badge } from "../../components/ui/badge"
import { Button } from "../../components/ui/button"
import { Card, CardContent, CardHeader, CardTitle } from "../../components/ui/card"
import { call } from "../../lib/api"
import { useT, useUILanguage } from "../../lib/i18n"
import { serverError } from "../../lib/resource"
import { cn } from "../../lib/utils"

/** What the guest-messages assistant may know (kamra.assistant_knowledge):
 *  questions or topics with their answer, Pending, Approved or Discarded.
 *  Only Approved ones with an answer reach the assistant. Approving needs
 *  the approve_knowledge permission; the server enforces every rule (the
 *  limits, the guest's data in an answer from a conversation), this page
 *  only shows them. */

const M = "kamra.assistant_knowledge."
const MAX_QUESTION = 300
const MAX_ANSWER = 4000

type Status = "Proposed" | "Approved" | "Discarded"

interface Entry {
  name: string
  question: string
  answer: string
  status: Status
  source: "Manual" | "Seed" | "Staff answer" | "Previous"
  reference: string
  from_conversation: boolean
  approved_by: string | null
  approved_at: string | null
  modified: string | null
}

interface Listing {
  entries: Entry[]
  approved_chars: number
  max_chars: number
  can_approve: boolean
}

const TABS: { status: Status; label: string }[] = [
  // the tabs name the list, in the plural: "knowledge|" keeps them apart from the singular status words
  { status: "Proposed", label: "knowledge|Pending" },
  { status: "Approved", label: "knowledge|Approved" },
  { status: "Discarded", label: "knowledge|Discarded" },
]

const SOURCE: Record<Entry["source"], string> = {
  Seed: "Web",
  "Staff answer": "Front desk",
  Manual: "By hand",
  Previous: "Previous",
}

/** The server's message in the user's language: serverError translates the
 *  fixed ones; the limit one carries a number. */
function useKnowledgeError() {
  const { t } = useT()
  return useCallback(
    (e: unknown) => {
      const text = serverError(e)
      const over = /would pass 60,000 characters by (\d+)/.exec(text)
      return over
        ? t("The approved text would pass 60,000 characters by {n}: shorten or discard something first.", { n: over[1] })
        : text
    },
    [t],
  )
}

export function AssistantKnowledge({ property }: { property: string }) {
  const { t } = useT()
  const lang = useUILanguage()
  const explain = useKnowledgeError()
  const [data, setData] = useState<Listing | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [tab, setTab] = useState<Status>("Proposed")
  const [adding, setAdding] = useState(false)
  const [picked, setPicked] = useState<string[]>([])
  const [busy, setBusy] = useState(false)

  const load = useCallback(() => {
    call<Listing>(`${M}entries`, { property })
      .then((d) => {
        setData(d)
        setPicked((p) => p.filter((n) => d.entries.some((e) => e.name === n && e.status === "Proposed")))
      })
      .catch((e) => setError(explain(e)))
  }, [property, explain])
  useEffect(load, [load])

  const shown = useMemo(() => {
    const rows = (data?.entries ?? []).filter((e) => e.status === tab)
    // the pending ones nobody has answered yet go first
    return tab === "Proposed" ? [...rows.filter((e) => !e.answer), ...rows.filter((e) => e.answer)] : rows
  }, [data, tab])

  if (!data) return <p className="py-6 text-sm text-zinc-400">{error ?? t("Loading…")}</p>

  const count = (s: Status) => data.entries.filter((e) => e.status === s).length
  const fmt = (n: number) => new Intl.NumberFormat(lang).format(n)
  const approvable = shown.filter((e) => e.answer).map((e) => e.name)

  async function approvePicked() {
    setBusy(true)
    setError(null)
    try {
      await call(`${M}set_status`, { property, names: picked, status: "Approved" })
      setPicked([])
      load()
    } catch (e) {
      setError(explain(e))
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="space-y-4">
      <Card>
        <CardHeader>
          <div className="flex flex-wrap items-start justify-between gap-3">
            <div className="min-w-0">
              <CardTitle>{t("AI assistant knowledge")}</CardTitle>
              <p className="mt-0.5 text-xs text-zinc-500">{t("Only what is approved reaches the AI.")}</p>
              <p className="mt-1 text-sm text-zinc-700">
                {t("{n} of {max} approved characters", { n: fmt(data.approved_chars), max: fmt(data.max_chars) })}
              </p>
              {!data.can_approve && (
                <p className="mt-1 text-xs text-amber-700">
                  {t("You can add and edit questions; approving them needs the approve_knowledge permission (Hotel Admin by default).")}
                </p>
              )}
            </div>
            {!adding && (
              <Button variant="outline" onClick={() => setAdding(true)}>
                <Plus className="me-1 inline size-4" aria-hidden />
                {t("Add question")}
              </Button>
            )}
          </div>
        </CardHeader>
        <CardContent className="space-y-3">
          {adding && (
            <NewEntry
              property={property}
              explain={explain}
              onDone={(saved) => {
                setAdding(false)
                if (saved) {
                  setTab("Proposed")
                  load()
                }
              }}
            />
          )}
          <div role="tablist" className="flex flex-wrap gap-1 border-b border-zinc-200">
            {TABS.map((x) => (
              <button
                key={x.status}
                role="tab"
                aria-selected={tab === x.status}
                onClick={() => setTab(x.status)}
                className={cn(
                  "-mb-px border-b-2 px-3 py-2 text-sm",
                  tab === x.status ? "border-brand-600 font-medium text-zinc-900" : "border-transparent text-zinc-500 hover:text-zinc-800",
                )}
              >
                {t(x.label)} <span className="text-zinc-400">{count(x.status)}</span>
              </button>
            ))}
          </div>
          {error && <p className="rounded-lg bg-rose-50 px-3 py-2 text-sm text-rose-700">{error}</p>}
          {tab === "Proposed" && data.can_approve && approvable.length > 0 && (
            <div className="flex flex-wrap items-center gap-2 text-sm">
              <label className="flex items-center gap-2 text-zinc-600">
                <input
                  type="checkbox"
                  checked={picked.length > 0 && approvable.every((n) => picked.includes(n))}
                  onChange={(e) => setPicked(e.target.checked ? approvable : [])}
                />
                {t("Select all with an answer")}
              </label>
              <Button onClick={approvePicked} disabled={busy || !picked.length}>
                <Check className="me-1 inline size-4" aria-hidden />
                {t("Approve selected")} {picked.length ? `(${picked.length})` : ""}
              </Button>
            </div>
          )}
          {shown.length === 0 && <p className="py-4 text-sm text-zinc-400">{t("Nothing here.")}</p>}
          <ul className="space-y-3">
            {shown.map((e) => (
              <Row
                key={`${e.name}:${e.modified}`}
                entry={e}
                property={property}
                canApprove={data.can_approve}
                picked={picked.includes(e.name)}
                onPick={(on) => setPicked((p) => (on ? [...p, e.name] : p.filter((n) => n !== e.name)))}
                explain={explain}
                onChanged={load}
              />
            ))}
          </ul>
        </CardContent>
      </Card>
    </div>
  )
}

function Counter({ n, max }: { n: number; max: number }) {
  return <span className={cn("text-xs", n > max ? "text-rose-600" : "text-zinc-400")}>{n} / {max}</span>
}

function Fields({
  question, answer, setQuestion, setAnswer,
}: {
  question: string
  answer: string
  setQuestion: (v: string) => void
  setAnswer: (v: string) => void
}) {
  const { t } = useT()
  return (
    <div className="space-y-2">
      <label className="block text-sm">
        <span className="mb-1 flex items-center justify-between text-xs font-medium text-zinc-500">
          {t("Question or topic")} <Counter n={question.trim().length} max={MAX_QUESTION} />
        </span>
        <input
          value={question}
          onChange={(e) => setQuestion(e.target.value)}
          className="w-full rounded-lg border border-zinc-300 bg-white px-3 py-1.5 text-sm"
        />
      </label>
      <label className="block text-sm">
        <span className="mb-1 flex items-center justify-between text-xs font-medium text-zinc-500">
          {t("Answer")} <Counter n={answer.trim().length} max={MAX_ANSWER} />
        </span>
        <textarea
          value={answer}
          onChange={(e) => setAnswer(e.target.value)}
          rows={Math.min(10, Math.max(3, answer.split("\n").length + 1))}
          className="w-full rounded-lg border border-zinc-300 bg-white px-3 py-1.5 text-sm"
        />
      </label>
    </div>
  )
}

function NewEntry({
  property, explain, onDone,
}: {
  property: string
  explain: (e: unknown) => string
  onDone: (saved: boolean) => void
}) {
  const { t } = useT()
  const [question, setQuestion] = useState("")
  const [answer, setAnswer] = useState("")
  const [error, setError] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)

  async function save() {
    setBusy(true)
    setError(null)
    try {
      await call(`${M}save`, { property, question, answer })
      onDone(true)
    } catch (e) {
      setError(explain(e))
    } finally {
      setBusy(false)
    }
  }

  const tooLong = question.trim().length > MAX_QUESTION || answer.trim().length > MAX_ANSWER
  return (
    <div className="space-y-3 rounded-lg border border-zinc-200 bg-zinc-50 p-4">
      <Fields question={question} answer={answer} setQuestion={setQuestion} setAnswer={setAnswer} />
      <p className="text-xs text-zinc-500">{t("It is saved as pending: the AI does not see it until it is approved.")}</p>
      {error && <p className="rounded-md bg-rose-50 px-3 py-2 text-sm text-rose-700">{error}</p>}
      <div className="flex flex-wrap gap-2">
        <Button onClick={save} disabled={busy || !question.trim() || tooLong}>
          {busy ? t("Saving…") : t("Add question")}
        </Button>
        <Button variant="ghost" onClick={() => onDone(false)}>{t("Cancel")}</Button>
      </div>
    </div>
  )
}

function Row({
  entry, property, canApprove, picked, onPick, explain, onChanged,
}: {
  entry: Entry
  property: string
  canApprove: boolean
  picked: boolean
  onPick: (on: boolean) => void
  explain: (e: unknown) => string
  onChanged: () => void
}) {
  const { t } = useT()
  const [question, setQuestion] = useState(entry.question)
  const [answer, setAnswer] = useState(entry.answer)
  const [error, setError] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)

  const dirty = question.trim() !== entry.question || answer.trim() !== entry.answer
  const tooLong = question.trim().length > MAX_QUESTION || answer.trim().length > MAX_ANSWER
  const pending = entry.status === "Proposed"

  async function run(...steps: (() => Promise<unknown>)[]) {
    setBusy(true)
    setError(null)
    try {
      for (const step of steps) await step()
      onChanged()
    } catch (e) {
      setError(explain(e))
      // what did go through (the save before a refused approval) shows on reload
      if (steps.length > 1) onChanged()
    } finally {
      setBusy(false)
    }
  }

  const save = () => call(`${M}save`, { property, name: entry.name, question, answer })
  const status = (s: Status) => () => call(`${M}set_status`, { property, names: [entry.name], status: s })
  const remove = () => {
    if (!confirm(t("Delete this question? This cannot be undone."))) return
    void run(() => call(`${M}remove`, { property, name: entry.name }))
  }

  return (
    <li className="rounded-lg border border-zinc-200 p-3">
      <div className="mb-2 flex flex-wrap items-center gap-2">
        {pending && canApprove && entry.answer && (
          <input
            type="checkbox"
            aria-label={t("Select")}
            checked={picked}
            onChange={(e) => onPick(e.target.checked)}
          />
        )}
        <Badge tone="zinc">{t(SOURCE[entry.source])}</Badge>
        {!entry.answer && <Badge tone="amber">{t("No answer")}</Badge>}
        {entry.status === "Approved" && entry.approved_by && (
          <span className="text-xs text-zinc-400">{t("Approved by {user}", { user: entry.approved_by })}</span>
        )}
      </div>
      <Fields question={question} answer={answer} setQuestion={setQuestion} setAnswer={setAnswer} />
      {error && <p className="mt-2 rounded-md bg-rose-50 px-3 py-2 text-sm text-rose-700">{error}</p>}
      <div className="mt-2 flex flex-wrap gap-2">
        {dirty && (
          <Button variant="outline" onClick={() => run(save)} disabled={busy || !question.trim() || tooLong}>
            <Save className="me-1 inline size-4" aria-hidden />
            {t("Save")}
          </Button>
        )}
        {entry.status !== "Approved" && canApprove && (
          <Button
            onClick={() => run(...(dirty ? [save] : []), status("Approved"))}
            disabled={busy || !answer.trim() || tooLong}
          >
            <Check className="me-1 inline size-4" aria-hidden />
            {t("Approve")}
          </Button>
        )}
        {entry.status !== "Proposed" && (
          <Button variant="outline" onClick={() => run(status("Proposed"))} disabled={busy}>
            <RotateCcw className="me-1 inline size-4" aria-hidden />
            {t("Back to pending")}
          </Button>
        )}
        {entry.status !== "Discarded" && (
          <Button variant="outline" onClick={() => run(status("Discarded"))} disabled={busy}>
            <X className="me-1 inline size-4" aria-hidden />
            {t("Discard")}
          </Button>
        )}
        {(entry.status !== "Approved" || canApprove) && (
          <Button variant="ghost" onClick={remove} disabled={busy}>
            <Trash2 className="me-1 inline size-4" aria-hidden />
            {t("Delete")}
          </Button>
        )}
      </div>
    </li>
  )
}
