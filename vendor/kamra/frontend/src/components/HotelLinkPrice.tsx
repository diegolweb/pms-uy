/*  Hotel Roosevelt (HR-561): in the booking's drawer, one line when the guest
    booked at the custom price of a «Booking link»: «Price of the booking
    link: US$300.00 (usual US$330.00) · user, date», read from the price
    itself (UY Booking Link Price, on the reservation's uy_link_price). Nothing
    shows for any other booking, nor when the field is not there. */

import { useEffect, useState } from "react"
import { frappeFetch } from "../lib/api"
import { fmtMoney } from "../lib/money"
import { t as translate, uiDateLocale, useUILanguage } from "../lib/i18n"

type Price = { total: number; usual_total: number | null; owner: string; creation: string }

export default function HotelLinkPrice({ reservation }: { reservation: string }) {
  useUILanguage()
  const [price, setPrice] = useState<Price | null>(null)

  useEffect(() => {
    let live = true
    setPrice(null)
    const q = new URLSearchParams({ doctype: "Reservation", filters: reservation, fieldname: "uy_link_price" })
    frappeFetch<{ message?: { uy_link_price?: string | null } }>(`/api/method/frappe.client.get_value?${q}`)
      .then((r) => {
        const name = r.message?.uy_link_price
        if (!name || !live) return
        return frappeFetch<{ data: Price }>(`/api/resource/${encodeURIComponent("UY Booking Link Price")}/${encodeURIComponent(name)}`)
          .then((p) => { if (live) setPrice(p.data) })
      })
      .catch(() => undefined) // without the field or the right to read it: no line
    return () => { live = false }
  }, [reservation])

  if (!price) return null
  const day = new Date(price.creation.replace(" ", "T")).toLocaleDateString(uiDateLocale(), { day: "numeric", month: "short", year: "numeric" })
  return (
    <div className="col-span-2">
      <dt className="text-xs text-zinc-400">{translate("Price of the booking link")}</dt>
      <dd className="mt-0.5 text-sm text-zinc-800">
        {translate("{price} (usual {usual}) · {user}, {date}", {
          price: fmtMoney(price.total), usual: price.usual_total != null ? fmtMoney(price.usual_total) : "-", user: price.owner, date: day,
        })}
      </dd>
    </div>
  )
}
