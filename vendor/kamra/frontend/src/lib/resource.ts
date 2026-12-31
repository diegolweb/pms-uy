// Generic Frappe REST resource helpers (list/create/update/delete).

import { call, frappeFetch } from "./api"

export type Row = Record<string, unknown> & { name: string }

export async function listResource(
  doctype: string,
  opts: {
    fields: string[]
    filters?: (string | number | string[])[][]
    orFilters?: (string | number)[][]
    orderBy?: string
    limit?: number
    start?: number
  },
): Promise<Row[]> {
  const params = new URLSearchParams({
    fields: JSON.stringify(opts.fields),
    limit_page_length: String(opts.limit ?? 100),
    limit_start: String(opts.start ?? 0),
    order_by: opts.orderBy ?? "modified desc",
  })
  if (opts.filters?.length) params.set("filters", JSON.stringify(opts.filters))
  if (opts.orFilters?.length)
    params.set("or_filters", JSON.stringify(opts.orFilters))
  // a long list of names does not fit in an address (the server takes 4 KB): the same question, in the body
  if (String(params).length > 3000)
    return call<Row[]>("frappe.client.get_list", {
      doctype,
      fields: opts.fields,
      filters: opts.filters,
      or_filters: opts.orFilters,
      order_by: params.get("order_by"),
      limit_start: opts.start ?? 0,
      limit_page_length: opts.limit ?? 100,
    })
  const res = await frappeFetch<{ data: Row[] }>(
    `/api/resource/${encodeURIComponent(doctype)}?${params}`,
  )
  return res.data
}

export async function createResource(
  doctype: string,
  data: Record<string, unknown>,
) {
  return frappeFetch(`/api/resource/${encodeURIComponent(doctype)}`, {
    method: "POST",
    body: JSON.stringify(data),
    once: true, // sent twice, it would be created twice
  })
}

export async function updateResource(
  doctype: string,
  name: string,
  data: Record<string, unknown>,
) {
  return frappeFetch(
    `/api/resource/${encodeURIComponent(doctype)}/${encodeURIComponent(name)}`,
    { method: "PUT", body: JSON.stringify(data) },
  )
}

export async function deleteResource(doctype: string, name: string) {
  return frappeFetch(
    `/api/resource/${encodeURIComponent(doctype)}/${encodeURIComponent(name)}`,
    { method: "DELETE" },
  )
}

export { serverError } from "./api"
