/* The Administrator's own password. Everyone else's is set in Settings, Staff
   & access: a link from an old email, or another account, only reads whom to
   ask. */

import { useMemo, useState, type ReactNode } from "react"
import { Link, useNavigate, useSearchParams } from "react-router-dom"
import { serverError, updatePassword } from "../lib/api"
import { asset } from "../lib/asset"
import { useAuth } from "../lib/auth"
import { useT, t as translate } from "../lib/i18n"
import { Button } from "../components/ui/button"

/** A password the policy finds too easy to guess: 417 from Frappe's
 *  handle_password_test_fail, whose message is a warning <div> and a <ul> of
 *  suggestions, in HTML; the message's sanitizer drops their class and style.
 *  Anything else keeps the generic text. */
function tooEasy(e: unknown): boolean {
  const { status, body } = e as { status?: number; body?: string }
  return status === 417 && /<(div|ul)[\s>]/.test(body ?? "")
}

const inputCls =
  "w-full rounded border border-[#E2E8F0] bg-[#ffffff] px-3 py-2 text-sm " +
  "text-[#191c1e] placeholder:text-[#6f7a71] " +
  "focus:outline-2 focus:outline-offset-1 focus:outline-[#1E7B4F]"

export default function UpdatePassword() {
  const { t } = useT()
  const { status, isAdministrator, refresh } = useAuth()
  const navigate = useNavigate()
  const [params] = useSearchParams()
  const byKey = params.has("key")

  const [oldPwd, setOldPwd] = useState("")
  const [pwd, setPwd] = useState("")
  const [confirm, setConfirm] = useState("")
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [done, setDone] = useState(false)

  const mismatch = useMemo(
    () => Boolean(confirm) && pwd !== confirm,
    [pwd, confirm],
  )

  if (status === "loading" && !byKey) {
    return (
      <Shell>
        <p className="text-sm text-[#6f7a71]">{t("Loading…")}</p>
      </Shell>
    )
  }

  if (byKey || !isAdministrator) {
    const signedIn = status === "authed"
    return (
      <Shell>
        <p className="text-sm text-[#3f4941]">
          {byKey
            ? t("This link no longer works. Ask the administrator for your password.")
            : signedIn
              ? t("Only the administrator can manage accounts.")
              : t("Forgot your password? Ask the administrator.")}
        </p>
        <Link
          to={signedIn ? "/" : "/login"}
          className="mt-4 inline-block text-sm font-medium text-[#1E7B4F] hover:underline"
        >
          {signedIn ? t("Back") : t("Back to sign in")}
        </Link>
      </Shell>
    )
  }

  async function submit() {
    if (mismatch || !pwd) return
    setBusy(true)
    setError(null)
    try {
      await updatePassword({
        new_password: pwd,
        old_password: oldPwd,
      })
      setDone(true)
      await refresh()
      if (import.meta.env.PROD) {
        window.location.assign("/kamra/")
      } else {
        navigate("/", { replace: true })
      }
    } catch (e) {
      if (tooEasy(e))
        setError(t("That password is too easy to guess. Use 3 or 4 unrelated words, or 12 characters or more, with no names or dates."))
      else setError(serverError(e))
    } finally {
      setBusy(false)
    }
  }

  return (
    <Shell>
      <h1 className="mb-1 text-lg font-semibold text-[#1C3F38]">
        {t("Change password")}
      </h1>
      <p className="mb-4 text-sm text-[#6f7a71]">
        {t("Enter your current password, then the new one twice.")}
      </p>

      <form
        className="space-y-3"
        onSubmit={(e) => {
          e.preventDefault()
          submit()
        }}
      >
        <label className="block">
          <span className="mb-1 block text-xs font-medium text-[#3f4941]">
            {t("Current password")}
          </span>
          <input
            className={inputCls}
            type="password"
            autoComplete="current-password"
            value={oldPwd}
            onChange={(e) => setOldPwd(e.target.value)}
            required
          />
        </label>
        <label className="block">
          <span className="mb-1 block text-xs font-medium text-[#3f4941]">
            {t("New password")}
          </span>
          <input
            className={inputCls}
            type="password"
            autoComplete="new-password"
            value={pwd}
            onChange={(e) => setPwd(e.target.value)}
            aria-describedby="password-rule"
            required
          />
          <span id="password-rule" className="mt-1 block text-xs text-[#6f7a71]">
            {t("Make it hard to guess: 3 or 4 unrelated words, or 12 characters or more. No names or dates.")}
          </span>
        </label>
        <label className="block">
          <span className="mb-1 block text-xs font-medium text-[#3f4941]">
            {t("Confirm new password")}
          </span>
          <input
            className={inputCls}
            type="password"
            autoComplete="new-password"
            value={confirm}
            onChange={(e) => setConfirm(e.target.value)}
            required
          />
        </label>

        {mismatch && (
          <p className="text-sm text-[#93000a]">{t("The new passwords do not match.")}</p>
        )}
        {error && (
          <div className="rounded border border-[#ffdad6] bg-[#fff8f7] px-3 py-2 text-sm text-[#93000a]">
            {translate(error)}
          </div>
        )}
        {done && (
          <p className="text-sm text-[#1E7B4F]">{t("Password updated. Signing you in…")}</p>
        )}

        <Button
          className="w-full justify-center rounded bg-[#1E7B4F] py-2 text-white hover:bg-[#00613a]"
          disabled={
            busy ||
            mismatch ||
            !pwd ||
            !confirm ||
            !oldPwd
          }
          type="submit"
        >
          {busy ? t("Saving…") : t("Save password")}
        </Button>
      </form>

      <Link
        to="/"
        className="mt-4 inline-block text-sm text-[#6f7a71] hover:text-[#1E7B4F]"
      >
        {t("Cancel")}
      </Link>
    </Shell>
  )
}

function Shell(props: { children: ReactNode }) {
  return (
    <div
      className="flex min-h-[100dvh] flex-col items-center justify-center bg-[#f7f9fb] px-4"
      style={{ colorScheme: "light" }}
    >
      <div className="fixed inset-x-0 top-0 h-[5px] bg-[#1C3F38]" aria-hidden />
      <div className="w-full max-w-sm">
        <div className="mb-6 flex flex-col items-center gap-2">
          <img src={asset("kamra-mark.svg")} alt="Kamra" className="size-16" />
          <span
            className="text-2xl font-semibold tracking-[0.02em] text-[#1C3F38]"
            style={{ fontFamily: "Montserrat, ui-sans-serif, system-ui, sans-serif" }}
          >
            kamra
            <span className="ml-1.5 align-middle text-[10px] font-semibold tracking-[0.4em] text-[#1E7B4F]">
              PMS
            </span>
          </span>
        </div>
        <div className="rounded border border-[#E2E8F0] bg-white p-6">{props.children}</div>
      </div>
    </div>
  )
}
