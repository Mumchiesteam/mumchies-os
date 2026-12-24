export const platforms = ['Shiprocket', 'Shadowfax', 'Delhivery']
export const labels = {
  awb: 'AWB',
  order: 'Order ID',
  partner: 'Shiprocket partner',
  booked: 'Booking date',
  status: 'Shipment status',
  asof: 'Status updated',
  pickup: 'Pickup date',
  due: 'Promised date',
  delivered: 'Delivery date',
  reason: 'Exception reason',
  ndr: 'NDR recorded',
  failed: 'Pickup scan failed',
  charge: 'Total billed ₹',
  payment: 'Payment mode',
  cod: 'Expected COD ₹',
  paid: 'Total remitted ₹',
  utr: 'UTR / reference',
}
export type Field = keyof typeof labels
export type Batch = {
  id: number
  filename: string
  source: string
  author: string
  count: number
  active: boolean
  uploaded: string
}
type Data = {
  awb: string
  ndr_at?: string
  order?: string
  partner?: string
  booked?: string
  status?: string
  pickup?: string
  delivered?: string
  due?: string
  reason?: string
  ndr?: boolean
  failed?: boolean
  charge?: number
  quote?: number
  payment?: string
  cod?: number
  paid?: number
  utr?: string
  asof?: string
}
export type Snapshot = Data & { osid: string; source: string }
export type Entry = { id: number; batch: number; fields: Data }
export type EventItem = { at: string; status: string; detail?: string }
type Parcel = Data & { source: string; osid?: string; key: string; history: EventItem[]; origin?: string }
export const day = (days = 0) => new Date(Date.now() + 19800000 + days * 86400000).toISOString().slice(0, 10)
export const keyFor = (source: string, awb: string) => source.toLowerCase() + '|' + awb.trim().toUpperCase()
export const clean = (s?: string) =>
  String(s || '')
    .replace(/[_-]/g, ' ')
    .trim()
function state(value?: string) {
  const s = clean(value).toLowerCase()
  if (
    /\brto\b|return to origin|return(ed|ing)? to (seller|client|origin)|^rts|return (delivered|completed|initiated|in transit)/.test(
      s,
    )
  )
    return 'RTO'
  if (/cancel/.test(s)) return 'Cancelled'
  if (/ndr|undeliver|delivery (attempt|fail)|not delivered|consignee unavailable/.test(s)) return 'NDR'
  if (/\bdelivered\b/.test(s)) return 'Delivered'
  if (/out for delivery|^ofd$/.test(s)) return 'Out for delivery'
  if (/transit|^picked up|^shipped|dispatched|in scan/.test(s)) return 'In transit'
  if (/pick ?up fail|not picked|missing scan|scan fail|pick ?up exception|pick ?up not done/.test(s))
    return 'Pickup failed'
  if (
    /book|manifest|scheduled|pickup|pick up|label|assigned|pending|created|ready to ship|^new$|^complete$/.test(s)
  )
    return 'Awaiting pickup'
  return clean(value) || 'Unknown'
}
const num = (n: number) => Math.round(n * 100) / 100
const numeric = (n: unknown): n is number => typeof n === 'number' && Number.isFinite(n)
const time = (s: string) => Date.parse(s.slice(0, 10) + 'T00:00:00Z')
function enrich(p: Parcel) {
  let phase = state(p.status)
  if (p.delivered && !['RTO', 'Cancelled'].includes(phase)) phase = 'Delivered'
  if (p.pickup && ['Awaiting pickup', 'Unknown', 'Pickup failed'].includes(phase)) phase = 'In transit'
  const delivered = phase === 'Delivered'
  const tat = delivered && p.pickup && p.delivered ? (time(p.delivered) - time(p.pickup)) / 86400000 : null
  const ontime = delivered && p.delivered && p.due ? p.delivered.slice(0, 10) <= p.due.slice(0, 10) : null
  const scan = !!p.failed || phase === 'Pickup failed'
  const lateScan = !!(
    !p.pickup &&
    p.booked &&
    phase === 'Awaiting pickup' &&
    Date.now() - Date.parse((p.booked.length === 10 ? p.booked + 'T23:59:59' : p.booked) + '+05:30') > 86400000
  )
  const missing =
    (scan || lateScan) &&
    !p.pickup &&
    !['Delivered', 'RTO', 'Cancelled', 'Out for delivery', 'In transit', 'NDR'].includes(phase)
  const ndr = phase !== 'Cancelled' && (!!p.ndr || phase === 'NDR')
  const hasCOD = !!(p.cod || p.paid || p.utr || /cod|cash on delivery/i.test(clean(p.payment)))
  const gap = delivered && numeric(p.cod) && numeric(p.paid) ? num(p.cod - p.paid) : null
  const recon = !hasCOD
    ? ''
    : !delivered
      ? p.paid
        ? 'Check payment'
        : 'Not delivered'
      : !numeric(p.cod)
        ? 'Missing expected'
        : !numeric(p.paid)
          ? 'No remittance data'
          : gap === 0
            ? 'Matched'
            : gap! > 0
              ? 'Short'
              : 'Excess'
  const date = (p.booked || p.pickup || p.delivered || p.asof || '').slice(0, 10)
  const problem = missing
    ? scan
      ? 'Pickup failed'
      : 'Check pickup'
    : phase === 'NDR' || phase === 'RTO'
      ? phase
      : ontime === false
        ? 'Late delivery'
        : p.reason && !delivered
          ? 'Exception'
          : ''
  return {
    ...p,
    date,
    phase,
    deliveredOK: delivered,
    tat: tat !== null && tat >= 0 ? tat : null,
    ontime,
    scan,
    missing,
    ndr,
    recon,
    gap,
    problem,
    carrier: p.source === 'Shiprocket' ? p.partner?.trim() || 'Unspecified' : p.source,
  }
}
export type Shipment = ReturnType<typeof enrich>
export function combine(os: Snapshot[], batches: Batch[], entries: Entry[]) {
  const records = new Map<string, Parcel>()
  const index = new Map(batches.filter((b) => b.active).map((b) => [b.id, b]))
  for (const row of os) {
    const key = keyFor(row.source, row.awb)
    records.set(key, {
      ...row,
      key,
      ndr: !!row.ndr || state(row.status) === 'NDR',
      failed: state(row.status) === 'Pickup failed',
      history: [],
      origin: 'Mumchies OS',
    })
  }
  const last = new Map<string, string>()
  for (const { batch, fields: f } of entries) {
    const b = index.get(batch)
    if (!b) continue
    const key = keyFor(b.source, f.awb)
    const p: Parcel = records.get(key) || { key, source: b.source, awb: f.awb, history: [] }
    const at = f.asof || f.delivered || b.uploaded
    const snapshot = f.asof || b.uploaded
    const changed = []
    for (const k of Object.keys(f) as (keyof Data)[]) {
      if (k === 'awb') continue
      if (k === 'ndr' || k === 'failed') {
        p[k] = !!(p[k] || f[k])
        continue
      }
      const attr = key + '|' + k
      const date = k === 'status' || k === 'asof' || k === 'delivered' ? at : snapshot
      const prior = last.get(attr) || (k === 'status' || k === 'asof' ? p.asof : undefined)
      if (prior && date < prior && date.slice(0, 10) !== prior.slice(0, 10)) continue
      if (prior && date.length > 10 && prior.length > 10 && date < prior) continue
      if (
        k === 'status' &&
        !f.asof &&
        !f.delivered &&
        ['Delivered', 'RTO', 'Cancelled'].includes(state(p.status)) &&
        !['Delivered', 'RTO', 'Cancelled'].includes(state(f.status))
      )
        continue
      Object.assign(p, { [k]: f[k] })
      last.set(attr, date)
      changed.push(k)
    }
    p.ndr = !!p.ndr || state(f.status) === 'NDR'
    p.failed = !!p.failed || state(f.status) === 'Pickup failed'
    p.origin = b.filename
    p.history.push({
      at,
      status: f.status || 'Source update',
      detail: [
        b.filename + ' · #' + batch,
        f.reason,
        f.charge != null ? 'Billed ₹' + f.charge : '',
        f.paid != null ? 'Remitted ₹' + f.paid : '',
        !changed.length && f.status ? 'Historical only' : '',
      ]
        .filter(Boolean)
        .join(' · '),
    })
    records.set(key, p)
  }
  return [...records.values()].map(enrich).sort((a, b) => b.date.localeCompare(a.date))
}
export const sum = (values: number[]) => num(values.reduce((a, b) => a + b, 0))
const mean = (values: number[]) => (values.length ? sum(values) / values.length : null)
export function stats(rows: Shipment[]) {
  const delivered = rows.filter((r) => r.deliveredOK).length
  const returns = rows.filter((r) => r.phase === 'RTO').length
  const eligible = rows.filter((r) => r.phase !== 'Cancelled').length
  const ndr = rows.filter((r) => r.ndr).length
  const due = rows.filter((r) => r.ontime !== null).length
  const ontime = rows.filter((r) => r.ontime).length
  const tat = rows.map((r) => r.tat).filter(numeric)
  const charges = rows.map((r) => r.charge).filter(numeric)
  const cod = rows.filter((r) => r.recon && r.deliveredOK)
  const paired = cod.filter((r) => r.gap !== null)
  const money = cod.map((r) => r.cod).filter(numeric)
  const paid = cod.map((r) => r.paid).filter(numeric)
  const short = paired.map((r) => r.gap!).filter((g) => g > 0)
  return {
    total: rows.length,
    delivered,
    returns,
    closed: returns + delivered,
    ndr,
    eligible,
    due,
    ontime,
    avg: mean(tat),
    tat: tat.length,
    charges: charges.length,
    cost: charges.length ? sum(charges) : null,
    unit: mean(charges),
    scans: rows.filter((r) => r.scan).length,
    missing: rows.filter((r) => r.missing).length,
    cod: cod.length,
    expected: money.length ? sum(money) : null,
    paid: paid.length ? sum(paid) : null,
    short: paired.length ? sum(short) : null,
    paired: paired.length,
    matched: paired.filter((r) => r.gap === 0).length,
    review: rows.filter((r) => r.recon && !['Not delivered', 'Matched'].includes(r.recon)).length,
  }
}
export function groups(rows: Shipment[], byPartner: boolean) {
  const m = new Map<string, Shipment[]>()
  for (const r of rows) {
    const k = byPartner && r.source === 'Shiprocket' ? 'Shiprocket · ' + r.carrier : r.source
    if (!m.has(k)) m.set(k, [])
    m.get(k)!.push(r)
  }
  return [...m].map(([name, list]) => ({ name, ...stats(list) })).sort((a, b) => b.total - a.total)
}
export function exportRows(name: string, rows: unknown[][]) {
  const csv = rows
    .map((row) =>
      row
        .map((v) => {
          const s = String(v ?? '')
          return (
            '"' + (typeof v === 'string' && /^[\s]*[+@=\-]/.test(s) ? "'" : '') + s.replaceAll('"', '""') + '"'
          )
        })
        .join(','),
    )
    .join('\r\n')
  const url = URL.createObjectURL(new Blob(['\ufeff' + csv], { type: 'text/csv;charset=utf-8' }))
  const a = document.createElement('a')
  a.href = url
  a.download = 'Mumchies-' + name + '-' + day() + '.csv'
  a.click()
  setTimeout(() => URL.revokeObjectURL(url), 3000)
}
