import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import type { ReactNode } from 'react'
import type { AuthUser } from '../auth-context'
import { apiBase, apiFetch } from '../services/orders'
import { getCourierIssueOptions, saveCourierIssue } from '../services/courierIssues'
import type { CourierIssuePayload } from '../services/courierIssues'
import {
  clean,
  combine,
  day,
  exportRows,
  groups,
  keyFor,
  labels,
  platforms,
  stats,
} from '../utils/courierPerformance'
import type { Batch, Entry, EventItem, Field, Shipment, Snapshot } from '../utils/courierPerformance'
import './courierPerformance.css'

const url = apiBase + '/api/v1/courier-performance'
const inr = (x?: number | null) =>
  x == null
    ? '—'
    : x.toLocaleString('en-IN', {
        style: 'currency',
        currency: 'INR',
        minimumFractionDigits: 0,
        maximumFractionDigits: 2,
      })
const count = (n: number) => n.toLocaleString('en-IN')
const pct = (a: number, b: number) => (b ? ((a * 100) / b).toFixed(1) + '%' : '—')
const days = (x: number | null) => (x === null ? '—' : x.toFixed(1) + ' d')
const date = (s?: string | null) =>
  s
    ? new Date(s.slice(0, 10) + 'T00:00:00Z').toLocaleDateString('en-IN', {
        day: 'numeric',
        month: 'short',
        year: '2-digit',
        timeZone: 'UTC',
      })
    : '—'
const stamp = (s: string) => date(s) + (s.length > 10 ? ' · ' + s.slice(11, 16) : '')
const fields = Object.keys(labels) as Field[]
const tabs = ['Performance', 'Shipments', 'COD reconciliation', 'Actions', 'Imports']
type Issue = CourierIssuePayload & { id: number }
type Inspect = { sheets: string[]; headers: string[]; sample: string[]; suggested: Record<string, number> }
const options = (a: string[]) => a.map((k) => <option key={k}>{k}</option>)
const info = (r: Shipment) => (r.source === 'Shiprocket' ? 'Shiprocket · ' + r.carrier : r.source)
function badge(s: string) {
  const color = ['Delivered', 'Matched', 'closed'].includes(s)
    ? 'green'
    : ['RTO', 'Pickup failed', 'NDR', 'Short', 'Check payment'].includes(s)
      ? 'red'
      : ['In transit', 'Out for delivery'].includes(s)
        ? 'blue'
        : 'amber'
  return <span className={'cp-chip ' + color}>{s}</span>
}
async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const r = await apiFetch(url + path, init)
  if (!r.ok) {
    const msg = (await r.json().catch(() => ({}))).detail
    throw new Error(
      typeof msg === 'string' ? msg : 'Could not load courier data (' + r.status + '). Please retry.',
    )
  }
  return r.json()
}
async function pages<T>(path: string, size: number, cursor: (x: T) => string, signal: AbortSignal) {
  const all: T[] = []
  let after = ''
  for (;;) {
    const part = await request<T[]>(path + (after ? '?after=' + encodeURIComponent(after) : ''), { signal })
    all.push(...part)
    if (part.length < size) return all
    after = cursor(part.at(-1)!)
  }
}
function Panel({
  title,
  children,
  close,
  wide = false,
}: {
  title: string
  children: ReactNode
  close: () => void
  wide?: boolean
}) {
  const ref = useRef<HTMLDialogElement>(null)
  useEffect(() => {
    const d = ref.current!
    d.showModal()
    return () => d.close()
  }, [])
  return (
    <dialog ref={ref} onCancel={close} className={'cp-dialog ' + (wide ? 'wide' : '')}>
      <div className="cp-top">
        <h3>{title}</h3>
        <button aria-label="Close" onClick={close}>
          ✕
        </button>
      </div>
      {children}
    </dialog>
  )
}
function Table({ columns, rows }: { columns: string[]; rows: ReactNode[][] }) {
  return (
    <div className="cp-scroll">
      <table>
        <thead>
          <tr>
            {columns.map((c) => (
              <th key={c}>{c}</th>
            ))}
          </tr>
        </thead>
        <tbody>
          {rows.map((row, i) => (
            <tr key={i}>
              {row.map((val, j) => (
                <td key={j}>{val}</td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
      {!rows.length && <p className="cp-empty">No matching records</p>}
    </div>
  )
}
function Cards({ items }: { items: [string, string, string, () => void][] }) {
  return (
    <div className="cp-cards">
      {items.map(([label, value, caption, click]) => (
        <button key={label} onClick={click}>
          <span>{label}</span>
          <strong>{value}</strong>
          <small>{caption}</small>
        </button>
      ))}
    </div>
  )
}
function chart(rows: Shipment[]) {
  const sorted = rows.filter((r) => r.date)
  if (!sorted.length) return <p className="cp-empty">Add dated shipments to see delivery outcomes.</p>
  const start = Date.parse(sorted.at(-1)!.date),
    end = Date.parse(sorted[0].date)
  const span = Math.ceil(((end - start) / 86400000 + 1) / 12)
  const data = Array.from({ length: Math.floor((end - start) / 86400000 / span) + 1 }, (_, i) => ({
    date: new Date(start + i * span * 86400000).toISOString(),
    ok: 0,
    rto: 0,
    other: 0,
  }))
  for (const r of sorted) {
    const bin = data[Math.floor((Date.parse(r.date) - start) / 86400000 / span)]
    bin[r.deliveredOK ? 'ok' : r.phase === 'RTO' ? 'rto' : 'other']++
  }
  const max = Math.max(1, ...data.map((d) => d.ok + d.rto + d.other))
  return (
    <>
      <div className="cp-top">
        <h3>Shipment outcomes</h3>
        <small>{span}-day groups</small>
      </div>
      <div className="cp-legend">
        <span>Delivered</span>
        <span>RTO</span>
        <span>Other</span>
      </div>
      <div className="cp-bars">
        {data.map((d, i) => (
          <div
            key={d.date}
            title={date(d.date) + ' · Delivered ' + d.ok + ' · RTO ' + d.rto + ' · Other ' + d.other}
          >
            <b>{d.ok + d.rto}</b>
            <i style={{ height: (104 * d.other) / max }} />
            <i style={{ height: (104 * d.rto) / max }} />
            <i style={{ height: (104 * d.ok) / max }} />
            <small>{data.length < 7 || i % 2 === 0 ? date(d.date).slice(0, 6) : ' '}</small>
          </div>
        ))}
      </div>
    </>
  )
}
const comp = [
  'Courier',
  'AWBs',
  'Delivered',
  'RTO',
  'RTO %',
  'On time',
  'NDR %',
  'Avg TAT',
  'Billed',
  'Avg bill',
  'Scan failures',
  'COD short',
]
function score(r: ReturnType<typeof stats> & { name: string }) {
  return [
    r.name,
    r.total,
    r.delivered,
    r.returns,
    pct(r.returns, r.closed),
    pct(r.ontime, r.due),
    pct(r.ndr, r.eligible),
    days(r.avg),
    r.cost,
    r.unit,
    r.scans,
    r.short,
  ]
}
const cuts: Record<string, (r: Shipment) => boolean> = {
  'All shipments': () => true,
  Exceptions: (r) => !!r.problem,
  Delivered: (r) => r.deliveredOK,
  RTO: (r) => r.phase === 'RTO',
  'NDR history': (r) => r.ndr,
  'Pickup failures': (r) => r.scan,
  'Check pickup': (r) => r.missing,
  'Late delivery': (r) => r.ontime === false,
  'On-time delivery': (r) => r.ontime === true,
  'TAT measured': (r) => r.tat !== null,
  Billed: (r) => r.charge != null,
  'In transit': (r) => r.phase === 'In transit' || r.phase === 'Out for delivery',
  'Awaiting pickup': (r) => r.phase === 'Awaiting pickup',
  Cancelled: (r) => r.phase === 'Cancelled',
  Undated: (r) => !r.date,
}
const codCuts = [
  'Needs review',
  'All COD',
  'Delivered COD',
  'Short',
  'Excess',
  'No remittance data',
  'Missing expected',
  'Matched',
  'Not delivered',
  'Check payment',
]
function unpack(notes?: string | null) {
  const parts = (notes || '').split('\n')
  const read = (k: string) => parts.find((l) => l.startsWith(k + ': '))?.slice(k.length + 2) || ''
  return {
    owner: read('Owner'),
    due: read('Follow-up'),
    replacement: read('Replacement AWB'),
    text: parts.filter((l) => !/^(Owner|Follow-up|Replacement AWB): /.test(l)).join('\n'),
  }
}

export default function CourierPerformance({ user }: { user: AuthUser }) {
  const admin = user.role !== 'operator'
  const [rows, setRows] = useState<Shipment[]>([]),
    [batches, setBatches] = useState<Batch[]>([]),
    [actions, setActions] = useState<Issue[]>([])
  const [types, setTypes] = useState<string[]>([])
  const [loading, setLoading] = useState(true),
    [working, setWorking] = useState(false),
    [error, setError] = useState(''),
    [notice, setNotice] = useState(''),
    [localErr, setLocalErr] = useState('')
  const [tab, setTab] = useState(0),
    [from, setFrom] = useState(day(-29)),
    [to, setTo] = useState(day()),
    [source, setSource] = useState(''),
    [partner, setPartner] = useState('')
  const [split, setSplit] = useState(true),
    [search, setSearch] = useState(''),
    [filter, setFilter] = useState('All shipments'),
    [page, setPage] = useState(0)
  const [focus, setFocus] = useState<Shipment | null>(null),
    [events, setEvents] = useState<EventItem[]>([]),
    [eventInfo, setEventInfo] = useState('')
  const [action, setAction] = useState<Partial<Issue> | null>(null)
  const [mode, setMode] = useState(''),
    [carrier, setCarrier] = useState(platforms[0]),
    [file, setFile] = useState<File>(),
    [inspect, setInspect] = useState<Inspect>(),
    [mapping, setMapping] = useState<Record<string, number>>({}),
    [sheet, setSheet] = useState(0),
    [header, setHeader] = useState(1)
  const ctrl = useRef<AbortController | null>(null)
  const load = useCallback(async () => {
    ctrl.current?.abort()
    const c = new AbortController()
    ctrl.current = c
    setLoading(true)
    setError('')
    try {
      const [b, a, o] = await Promise.all([
        request<Batch[]>('/batches'),
        request<Issue[]>('/actions'),
        getCourierIssueOptions(),
      ])
      if (c.signal.aborted) return
      const os = await pages<Snapshot>('/os', 750, (x) => x.osid, c.signal)
      const entries = b.some((x) => x.active)
        ? await pages<Entry>('/entries', 1000, (x) => String(x.id), c.signal)
        : []
      if (!c.signal.aborted) {
        setBatches(b)
        setActions(a)
        setTypes(o.issue_types)
        setRows(combine(os, b, entries))
      }
    } catch (e) {
      if (!c.signal.aborted)
        setError((e as Error).message + ' Refresh to retry. Previously loaded records may be out of date.')
    } finally {
      if (!c.signal.aborted) setLoading(false)
    }
  }, [])
  useEffect(() => {
    void load()
    return () => ctrl.current?.abort()
  }, [load])
  useEffect(() => {
    if (!focus) return
    const c = new AbortController()
    setEvents([])
    setEventInfo('Reading tracking events…')
    request<EventItem[]>('/events?' + new URLSearchParams({ awb: focus.awb, source: focus.source }), {
      signal: c.signal,
    })
      .then((x) => {
        if (!c.signal.aborted) {
          setEvents(x)
          setEventInfo('')
        }
      })
      .catch(() => {
        if (!c.signal.aborted) setEventInfo('Tracking events unavailable. Reopen to retry.')
      })
    return () => c.abort()
  }, [focus])
  const byKey = useMemo(() => new Map(rows.map((r) => [r.key, r])), [rows])
  const selected = useMemo(
    () =>
      rows.filter(
        (r) =>
          (!from || r.date >= from) &&
          (!to || (!!r.date && r.date <= to)) &&
          (!source || r.source === source) &&
          (!partner || r.carrier === partner),
      ),
    [rows, from, to, source, partner],
  )
  const metrics = useMemo(() => stats(selected), [selected])
  const ranked = useMemo(() => groups(selected, split), [selected, split])
  const within = useMemo(() => new Set(selected.map((r) => r.key)), [selected])
  const associated = actions.filter((a) => {
    const k = keyFor(a.courier, a.awb)
    return byKey.has(k)
      ? within.has(k)
      : !partner &&
          (!source || source === a.courier) &&
          (!from || a.date_raised >= from) &&
          (!to || a.date_raised <= to)
  })
  const open = associated.filter((a) => a.status === 'open')
  const q = search.trim().toLowerCase().replace(/^#/, '')
  const match = (...v: unknown[]) => !q || v.join(' ').toLowerCase().includes(q)
  const parcels =
    tab === 1 || tab === 2
      ? selected.filter(
          (r) =>
            match(r.awb, r.order, r.osid, r.utr, r.reason, r.carrier, r.status, r.phase) &&
            (tab === 1
              ? cuts[filter]?.(r)
              : r.recon &&
                (filter === 'All COD' ||
                  (filter === 'Needs review'
                    ? !['Matched', 'Not delivered'].includes(r.recon)
                    : filter === 'Delivered COD'
                      ? r.deliveredOK
                      : r.recon === filter))),
        )
      : []
  const issues = associated.filter(
    (a) =>
      (filter === 'All actions' || a.status === filter.toLowerCase()) &&
      match(a.awb, a.notes, a.raised_by, a.issue_type, byKey.get(keyFor(a.courier, a.awb))?.order),
  )
  const size = 25,
    total = tab === 3 ? issues.length : parcels.length,
    offset = Math.min(page, Math.max(0, Math.ceil(total / size) - 1)) * size
  function go(i: number, cut = ['', 'All shipments', 'Needs review', 'Open', ''][i]) {
    setTab(i)
    setFilter(cut)
    setPage(0)
    setSearch('')
    setNotice('')
  }
  function reset() {
    setFrom('')
    setTo('')
    setSource('')
    setPartner('')
    setPage(0)
  }
  function start(kind: string) {
    setMode(kind)
    setFile(undefined)
    setSheet(0)
    setHeader(1)
    setInspect(undefined)
    setLocalErr('')
    setCarrier(platforms.includes(source) ? source : platforms[0])
  }
  function edit(a: Partial<Issue>) {
    setLocalErr('')
    setAction(a)
  }
  function track(r: Shipment) {
    edit({
      awb: r.awb,
      courier: r.source,
      issue_type: r.missing
        ? 'Missing Pickup Scan'
        : r.phase === 'RTO'
          ? 'RTO Issue'
          : r.recon === 'Short'
            ? 'COD Reconciliation'
            : 'Delivery Issue',
    })
  }
  async function run(fn: () => Promise<void>, modal = true) {
    setWorking(true)
    setLocalErr('')
    setError('')
    try {
      await fn()
    } catch (e) {
      ;(modal ? setLocalErr : setError)((e as Error).message)
    } finally {
      setWorking(false)
    }
  }
  function fileRequest(save: boolean) {
    if (!file) return
    void run(async () => {
      const params = new URLSearchParams({
        name: file.name,
        source: carrier,
        header: String(header),
        sheet: String(sheet),
      })
      if (save) {
        const cols = { ...mapping }
        if (carrier !== 'Shiprocket') delete cols.partner
        params.set('columns', JSON.stringify(cols))
      }
      const init = { method: 'POST', body: file, headers: { 'Content-Type': 'application/octet-stream' } }
      if (!save) {
        const data = await request<Inspect>('/file?' + params, init)
        setInspect(data)
        setMapping(data.suggested)
      } else {
        const result = await request<{ count: number; distinct: number }>('/file?' + params, init)
        await saved(result)
      }
    })
  }
  async function saved(result: { count: number; distinct: number }) {
    setMode('')
    reset()
    go(1)
    setNotice(
      'Saved ' +
        count(result.count) +
        ' rows for ' +
        count(result.distinct) +
        ' unique AWBs. Showing all dates and platforms.',
    )
    await load()
  }
  function exportReport() {
    if (tab === 0)
      exportRows('comparison', [
        comp,
        ...ranked.map(score),
        score({ ...metrics, name: 'Total' }),
        [],
        ['From', from || 'All', 'To', to || 'All', 'Platform', source || 'All', 'Partner', partner || 'All'],
        ['RTO denominator', 'Delivered + RTO'],
        ['On-time denominator', 'Delivered with actual and promised dates'],
        ['NDR denominator', 'All except cancelled'],
        ['Billed AWBs', metrics.charges, 'TAT measured', metrics.tat, 'COD paired', metrics.paired],
      ])
    else if (tab === 3)
      exportRows('actions', [
        [
          'AWB',
          'Order',
          'Courier',
          'Type',
          'Raised',
          'Raised by',
          'Owner',
          'Follow-up',
          'Replacement AWB',
          'Status',
          'Closed',
          'Notes',
        ],
        ...issues.map((a) => {
          const n = unpack(a.notes)
          return [
            a.awb,
            byKey.get(keyFor(a.courier, a.awb))?.order,
            a.courier,
            a.issue_type,
            a.date_raised,
            a.raised_by,
            n.owner,
            n.due,
            n.replacement,
            a.status,
            a.closure_date,
            n.text,
          ]
        }),
      ])
    else
      exportRows(tab === 1 ? 'shipments' : 'COD', [
        [
          'Platform',
          'Partner',
          'AWB',
          'Order ID',
          'Booked',
          'Status',
          'Pickup',
          'Due',
          'Delivered',
          'TAT days',
          'NDR',
          'Pickup failure',
          'Check pickup',
          'Reason',
          'Billed INR',
          'Quote INR',
          'Payment',
          'Expected COD',
          'Remitted',
          'Gap',
          'Reconciliation',
          'UTR',
          'Last source',
        ],
        ...parcels.map((r) => [
          r.source,
          r.partner,
          r.awb,
          r.order,
          r.booked,
          r.phase,
          r.pickup,
          r.due,
          r.delivered,
          r.tat,
          r.ndr,
          r.scan,
          r.missing,
          r.reason,
          r.charge,
          r.quote,
          r.payment,
          r.cod,
          r.paid,
          r.gap,
          r.recon,
          r.utr,
          r.origin,
        ]),
      ])
  }
  const m = metrics
  const awbLink = (r: Shipment) => (
    <button className="link" onClick={() => setFocus(r)}>
      {r.awb}
    </button>
  )
  const history: EventItem[] = focus
    ? [
        ...focus.history,
        ...events,
        ...[
          [focus.booked, 'Booked'],
          [focus.pickup, 'Picked up'],
          [focus.ndr_at, 'NDR'],
          [focus.delivered, focus.phase === 'RTO' ? 'Delivery date on return record' : 'Delivered'],
          [focus.asof, focus.status],
        ]
          .filter(([d, s]) => d && s)
          .map(([at, status]) => ({ at: at!, status: status! })),
      ]
        .sort((a, b) => b.at.localeCompare(a.at))
        .filter(
          (e, i, all) =>
            all.findIndex(
              (v) => v.at === e.at && clean(v.status).toLowerCase() === clean(e.status).toLowerCase(),
            ) === i,
        )
    : []
  const actionData = unpack(action?.notes)
  const missingDates = rows.filter((r) => !r.date).length
  const formError = localErr && (
    <p role="alert" className="cp-error">
      {localErr}
    </p>
  )
  return (
    <section className="cp">
      <div className="cp-top">
        <div>
          <h2>Courier performance</h2>
          <p>Tracking, costs and shipment recovery</p>
        </div>
        <div className="cp-row">
          <button onClick={() => void load()} disabled={loading || working}>
            {loading ? 'Refreshing…' : 'Refresh'}
          </button>
          {tab !== 4 && (
            <button disabled={loading || !(tab === 0 ? m.total : total)} onClick={exportReport}>
              Export CSV
            </button>
          )}
          {admin && (
            <>
              <button onClick={() => start('manual')}>+ Add shipment</button>
              <button className="primary" onClick={() => start('file')}>
                Import data
              </button>
            </>
          )}
        </div>
      </div>
      <div className="cp-nav">
        {tabs.map((t, i) => (
          <button key={t} className={i === tab ? 'selected' : ''} onClick={() => go(i)}>
            {t}
            {i === 3 && <b>{open.length}</b>}
          </button>
        ))}
      </div>
      {error && (
        <p role="alert" className="cp-error">
          {error}
        </p>
      )}
      {notice && (
        <p role="status" className="cp-notice">
          {notice}
        </p>
      )}
      {tab !== 4 && (
        <div className="cp-row cp-filters">
          <label>
            From
            <input
              type="date"
              value={from}
              max={to}
              onChange={(e) => {
                setFrom(e.target.value)
                setPage(0)
              }}
            />
          </label>
          <label>
            Through
            <input
              type="date"
              value={to}
              min={from}
              onChange={(e) => {
                setTo(e.target.value)
                setPage(0)
              }}
            />
          </label>
          <label>
            Courier
            <select
              value={source}
              onChange={(e) => {
                setSource(e.target.value)
                setPartner('')
                setPage(0)
              }}
            >
              <option value="">All couriers</option>
              {options([...new Set([...platforms, ...rows.map((r) => r.source)])])}
            </select>
          </label>
          <label>
            Shiprocket partner
            <select
              disabled={!!source && source !== 'Shiprocket'}
              value={partner}
              onChange={(e) => {
                setPartner(e.target.value)
                if (e.target.value) setSource('Shiprocket')
                setPage(0)
              }}
            >
              <option value="">All partners</option>
              {options([...new Set(rows.filter((r) => r.source === 'Shiprocket').map((r) => r.carrier))].sort())}
            </select>
          </label>
          <button
            onClick={() => {
              setFrom(day(-29))
              setTo(day())
              setPage(0)
            }}
          >
            30 days
          </button>
          <button
            onClick={() => {
              setFrom(day(-89))
              setTo(day())
              setPage(0)
            }}
          >
            90 days
          </button>
          <button onClick={reset}>Reset all</button>
          <small>
            {count(m.total)} of {count(rows.length)} AWBs · IST
          </small>
        </div>
      )}
      {tab !== 4 && (from || to) && missingDates > 0 && (
        <small>
          {count(missingDates)} undated shipments are outside the date filter.{' '}
          <button
            className="link"
            onClick={() => {
              reset()
              go(1, 'Undated')
            }}
          >
            Review undated AWBs
          </button>
        </small>
      )}
      {tab !== 4 && from && to && from > to && (
        <p className="cp-error">The start date must be on or before the end date.</p>
      )}
      {loading && !rows.length ? (
        <div className="cp-box cp-empty">Reading OS bookings, tracking events and saved imports…</div>
      ) : (
        <>
          {tab === 0 && (
            <>
              {!m.total && (
                <div className="cp-box cp-top">
                  <p>
                    {rows.length
                      ? 'No shipments in this range. Reset all to include undated records.'
                      : 'No shipment records available. Imports and manual entries appear here.'}
                  </p>
                  <button onClick={reset}>Show all dates</button>
                </div>
              )}
              <Cards
                items={[
                  ['Shipments', count(m.total), count(m.delivered) + ' delivered', () => go(1)],
                  [
                    'RTO rate',
                    pct(m.returns, m.closed),
                    m.returns + ' of ' + m.closed + ' outcomes',
                    () => go(1, 'RTO'),
                  ],
                  [
                    'On-time delivery',
                    pct(m.ontime, m.due),
                    m.ontime + ' of ' + m.due + ' measured',
                    () => go(1, 'On-time delivery'),
                  ],
                  ['NDR rate', pct(m.ndr, m.eligible), m.ndr + ' affected AWBs', () => go(1, 'NDR history')],
                  ['Delivery TAT', days(m.avg), m.tat + ' pickup-to-delivery pairs', () => go(1, 'TAT measured')],
                  [
                    'Billed charges',
                    inr(m.cost),
                    m.charges + ' billed · ' + inr(m.unit) + ' avg',
                    () => go(1, 'Billed'),
                  ],
                  [
                    'Pickup scan failures',
                    count(m.scans),
                    m.missing + ' pickups to check',
                    () => go(1, 'Pickup failures'),
                  ],
                  ['COD shortfall', inr(m.short), m.paired + ' paired · ' + m.review + ' to review', () => go(2)],
                ]}
              />
              <div className="cp-charts">
                <div className="cp-box">{chart(selected)}</div>
                <div className="cp-box">
                  <div className="cp-top">
                    <h3>Recovery queue</h3>
                    <button className="link" onClick={() => go(3)}>
                      {open.length} open actions
                    </button>
                  </div>
                  {(['Check pickup', 'NDR history', 'Late delivery', 'RTO'] as const).map((k) => {
                    const n = selected.filter(cuts[k]).length
                    return (
                      <button key={k} className="cp-bar" onClick={() => go(1, k)}>
                        <span>{k}</span>
                        <i>
                          <em style={{ width: pct(n, m.total) || '0%' }} />
                        </i>
                        <b>{n}</b>
                      </button>
                    )
                  })}
                </div>
              </div>
              <div className="cp-box">
                <div className="cp-top">
                  <h3>Courier comparison</h3>
                  <label className="cp-inline">
                    <input type="checkbox" checked={split} onChange={(e) => setSplit(e.target.checked)} /> Split
                    Shiprocket by partner
                  </label>
                </div>
                <Table
                  columns={comp}
                  rows={ranked.map((r) => {
                    const values: ReactNode[] = score(r)
                    values[0] = (
                      <button
                        className="link"
                        onClick={() => {
                          const part = r.name.split(' · ')
                          setSource(part[0])
                          setPartner(part.slice(1).join(' · '))
                          go(1)
                        }}
                      >
                        {r.name}
                      </button>
                    )
                    values[8] = inr(r.cost)
                    values[9] = inr(r.unit)
                    values[11] = inr(r.short)
                    return values
                  })}
                />
                <details>
                  <summary>How these metrics are calculated</summary>
                  <p>
                    One shipment per platform and AWB. Filter dates use booking, then pickup, delivery or status
                    update in IST. Reset all includes undated records. Returned and replacement AWBs count
                    separately.
                  </p>
                  <p>
                    RTO includes initiated, in-transit and completed returns divided by delivered plus RTO
                    shipments. NDR counts any recorded failure to deliver once per non-cancelled AWB. On time uses
                    delivered shipments with both a promise and actual delivery date. TAT is the average calendar
                    days from recorded pickup to delivery.
                  </p>
                  <p>
                    Pickup failures require a flag or failed status. Check pickup also includes bookings still
                    awaiting a scan after 24 hours. Billed amounts exclude OS freight estimates. COD shortfall sums
                    positive gaps on delivered AWBs with both amounts present. Missing values appear as —. OS data
                    can lag courier reports.
                  </p>
                </details>
              </div>
            </>
          )}
          {tab === 2 && (
            <>
              <Cards
                items={[
                  ['Expected COD', inr(m.expected), m.cod + ' delivered COD AWBs', () => go(2, 'Delivered COD')],
                  [
                    'Remitted',
                    inr(m.paid),
                    m.matched + ' matched of ' + m.paired + ' paired',
                    () => go(2, 'Matched'),
                  ],
                  ['Shortfall', inr(m.short), 'Positive gaps only', () => go(2, 'Short')],
                  ['Needs review', count(m.review), 'Missing data or mismatches', () => go(2)],
                ]}
              />
              <p>
                Totals include known amounts on delivered COD shipments. Only paired amounts contribute to
                shortfall. For partial COD, enter the balance due at delivery.
              </p>
            </>
          )}
          {tab > 0 && tab < 4 && (
            <div className="cp-box">
              <div className="cp-top">
                <h3>
                  {tabs[tab]} · {count(total)}
                </h3>
                <div className="cp-row">
                  <input
                    type="search"
                    aria-label="Search"
                    placeholder={tab === 3 ? 'AWB, order, owner or issue' : 'AWB, order, UTR or reason'}
                    value={search}
                    onChange={(e) => {
                      setSearch(e.target.value)
                      setPage(0)
                    }}
                  />
                  <select
                    aria-label="Filter results"
                    value={filter}
                    onChange={(e) => {
                      setFilter(e.target.value)
                      setPage(0)
                    }}
                  >
                    {options(
                      tab === 1 ? Object.keys(cuts) : tab === 2 ? codCuts : ['Open', 'Closed', 'All actions'],
                    )}
                  </select>
                  {tab === 3 && (
                    <button className="primary" onClick={() => edit({})}>
                      + New action
                    </button>
                  )}
                </div>
              </div>
              {tab === 3 && (
                <p>
                  Shared with Reconciliation › Courier Issues. Unlinked actions use their raised date. Tracking an
                  action does not book a courier or contact a customer.
                </p>
              )}
              {tab === 3 ? (
                <Table
                  columns={[
                    'AWB',
                    'Order',
                    'Courier',
                    'Action',
                    'Owner',
                    'Follow-up',
                    'Replacement AWB',
                    'Status',
                    'Raised',
                    '',
                  ]}
                  rows={issues.slice(offset, offset + size).map((a) => {
                    const n = unpack(a.notes),
                      r = byKey.get(keyFor(a.courier, a.awb))
                    return [
                      r ? awbLink(r) : a.awb,
                      r?.order || '—',
                      a.courier,
                      a.issue_type,
                      n.owner || a.raised_by,
                      <span className={n.due && n.due < day() && a.status === 'open' ? 'overdue' : ''}>
                        {date(n.due)}
                      </span>,
                      n.replacement || '—',
                      badge(a.status),
                      date(a.date_raised),
                      <button onClick={() => edit(a)}>Edit</button>,
                    ]
                  })}
                />
              ) : (
                <Table
                  columns={
                    tab === 1
                      ? ['AWB', 'Order', 'Courier', 'Booked', 'Status', 'TAT', 'Billed', 'Exception / reason', '']
                      : ['AWB', 'Order', 'Courier', 'Payment', 'Expected', 'Remitted', 'Gap', 'UTR', 'Result', '']
                  }
                  rows={parcels
                    .slice(offset, offset + size)
                    .map((r) => [
                      awbLink(r),
                      r.order || '—',
                      info(r),
                      ...(tab === 1
                        ? [
                            date(r.booked),
                            badge(r.phase),
                            days(r.tat),
                            inr(r.charge),
                            <span className="cp-reason">{r.reason || r.problem || '—'}</span>,
                          ]
                        : [
                            clean(r.payment) || 'COD',
                            inr(r.cod),
                            inr(r.paid),
                            inr(r.gap),
                            r.utr || '—',
                            badge(r.recon),
                          ]),
                      <button onClick={() => track(r)}>+ Action</button>,
                    ])}
                />
              )}
              {total > size && (
                <div className="cp-top">
                  <small>
                    {offset + 1}–{Math.min(offset + size, total)} of {count(total)}
                  </small>
                  <div className="cp-row">
                    <button disabled={!offset} onClick={() => setPage(offset / size - 1)}>
                      Previous
                    </button>
                    <button disabled={offset + size >= total} onClick={() => setPage(offset / size + 1)}>
                      Next
                    </button>
                  </div>
                </div>
              )}
            </div>
          )}
          {tab === 4 && (
            <div className="cp-box">
              <div className="cp-top">
                <h3>Source history</h3>
                <button onClick={() => exportRows('template', [fields.map((k) => labels[k].replace(' ₹', ''))])}>
                  CSV template
                </button>
              </div>
              <p>
                Original files are retained. Select a filename to download it if you have admin access. Excluding a
                batch removes its contribution on refresh. OS bookings and actions are unaffected.{' '}
                {admin ? '' : 'An owner or admin can import data and download originals.'}
              </p>
              <Table
                columns={['Batch', 'Source file', 'Platform', 'Rows', 'Saved by', 'Imported IST', 'State', '']}
                rows={batches.map((b) => [
                  b.id,
                  admin ? (
                    <button
                      className="link"
                      onClick={() =>
                        void run(async () => {
                          const r = await apiFetch(url + '/batches/' + b.id)
                          if (!r.ok) throw new Error('Original unavailable.')
                          const a = document.createElement('a')
                          a.href = URL.createObjectURL(await r.blob())
                          a.download = b.filename
                          a.click()
                          setTimeout(() => URL.revokeObjectURL(a.href), 5000)
                        }, false)
                      }
                    >
                      {b.filename}
                    </button>
                  ) : (
                    b.filename
                  ),
                  b.source,
                  b.count,
                  b.author,
                  stamp(b.uploaded),
                  b.active ? 'Included' : 'Excluded',
                  admin && (
                    <button
                      disabled={working}
                      onClick={() =>
                        void run(async () => {
                          await request('/batches/' + b.id + '?active=' + !b.active, { method: 'PUT' })
                          await load()
                        }, false)
                      }
                    >
                      {b.active ? 'Exclude' : 'Restore'}
                    </button>
                  ),
                ])}
              />
            </div>
          )}
        </>
      )}
      {focus && (
        <Panel title={'AWB ' + focus.awb} close={() => setFocus(null)}>
          <div className="cp-top">
            <span>
              {info(focus)} · Order {focus.order || '—'}
            </span>
            {badge(focus.phase)}
          </div>
          <div className="cp-grid">
            {Object.entries({
              Booked: date(focus.booked),
              Pickup: date(focus.pickup),
              Promised: date(focus.due),
              Delivered: date(focus.delivered),
              Billed: inr(focus.charge),
              'OS freight estimate': inr(focus.quote),
              'Expected COD': inr(focus.cod),
              Remitted: inr(focus.paid),
              Payment: clean(focus.payment) || '—',
              UTR: focus.utr || '—',
              Reconciliation: focus.recon || '—',
              'OS order ID': focus.osid || '—',
            }).map(([k, v]) => (
              <div key={k}>
                <small>{k}</small>
                <b>{v}</b>
              </div>
            ))}
          </div>
          <p>
            <b>Exception reason</b> · {focus.reason || focus.problem || 'None recorded'}
          </p>
          <div className="cp-top">
            <h3>Recovery actions</h3>
            <button className="primary" onClick={() => track(focus)}>
              + Action
            </button>
          </div>
          {actions
            .filter((a) => keyFor(a.courier, a.awb) === focus.key || unpack(a.notes).replacement === focus.awb)
            .map((a) => (
              <div className="cp-top" key={a.id}>
                <button className="link" onClick={() => edit(a)}>
                  {a.issue_type} · {a.awb}
                </button>
                {badge(a.status)}
                <p className="cp-note">{a.notes}</p>
              </div>
            ))}
          <h3>Status timeline</h3>
          {focus.status && <strong>Current · {clean(focus.status)}</strong>}
          <p>{eventInfo || 'Newest first · IST. Undated imports use the time saved.'}</p>
          {history.map((e, i) => (
            <div className="cp-event" key={i}>
              <small>{stamp(e.at)}</small>
              <strong>{clean(e.status)}</strong>
              <p>{e.detail}</p>
            </div>
          ))}
          {!history.length && !eventInfo && <p>No dated events recorded.</p>}
        </Panel>
      )}
      {action && (
        <Panel title={action.id ? 'Update action' : 'New recovery action'} close={() => setAction(null)}>
          <form
            onSubmit={(e) => {
              e.preventDefault()
              const fd = new FormData(e.currentTarget)
              const read = (k: string) => String(fd.get(k) || '').trim()
              void run(async () => {
                const replacement = read('replacement').toUpperCase()
                if (replacement && replacement === read('awb').toUpperCase())
                  throw new Error('The replacement AWB must be different.')
                const notes = [
                  read('owner') && 'Owner: ' + read('owner'),
                  read('due') && 'Follow-up: ' + read('due'),
                  replacement && 'Replacement AWB: ' + replacement,
                  read('notes'),
                ]
                  .filter(Boolean)
                  .join('\n')
                const status = read('status') === 'closed' ? 'closed' : 'open'
                await saveCourierIssue(
                  {
                    awb: read('awb').toUpperCase(),
                    courier: read('courier'),
                    date_raised: action.date_raised || day(),
                    raised_by: action.raised_by || user.display_name || user.username,
                    issue_type: read('type'),
                    notes,
                    status,
                    closure_date: status === 'closed' ? action.closure_date || day() : null,
                  },
                  action.id,
                )
                setAction(null)
                setNotice('Action saved in Courier Issues.')
                setActions(await request<Issue[]>('/actions'))
              })
            }}
          >
            <div className="cp-grid">
              <label>
                AWB
                <input required maxLength={128} name="awb" defaultValue={action.awb} />
              </label>
              <label>
                Courier
                <select name="courier" defaultValue={action.courier || source || platforms[0]}>
                  {options([...new Set([...platforms, 'Other', ...(action.courier ? [action.courier] : [])])])}
                </select>
              </label>
              <label>
                Action
                <select required name="type" defaultValue={action.issue_type}>
                  {options(types)}
                </select>
              </label>
              <label>
                Status
                <select name="status" defaultValue={action.status}>
                  <option value="open">Open</option>
                  <option value="closed">Closed</option>
                </select>
              </label>
              <label>
                Owner
                <input
                  name="owner"
                  required
                  maxLength={100}
                  defaultValue={actionData.owner || action.raised_by || user.display_name}
                />
              </label>
              <label>
                Follow-up
                <input name="due" type="date" defaultValue={actionData.due} />
              </label>
            </div>
            <label>
              Replacement AWB
              <input name="replacement" maxLength={128} defaultValue={actionData.replacement} />
            </label>
            <label>
              Next steps, customer impact or resolution
              <textarea rows={4} name="notes" maxLength={4600} defaultValue={actionData.text} />
            </label>
            <p>Saved in Courier Issues. No shipment or customer message will be sent.</p>
            {formError}
            <button className="primary" disabled={working}>
              Save action
            </button>
          </form>
        </Panel>
      )}
      {mode && (
        <Panel
          title={mode === 'file' ? 'Import shipment data' : 'Add or update a shipment'}
          wide
          close={() => setMode('')}
        >
          <p>
            Use one platform per file. AWBs must be stored as text. Blank fields leave existing values unchanged.
            Use cumulative amounts per AWB, including all billed fees and only the COD balance due at the door.
          </p>
          <label>
            Courier platform
            <select value={carrier} onChange={(e) => setCarrier(e.target.value)}>
              {options(platforms)}
            </select>
          </label>
          {mode === 'manual' ? (
            <form
              onSubmit={(e) => {
                e.preventDefault()
                const data = Object.fromEntries(new FormData(e.currentTarget))
                void run(async () =>
                  saved(
                    await request('/entry?source=' + carrier, {
                      method: 'POST',
                      headers: { 'Content-Type': 'application/json' },
                      body: JSON.stringify(data),
                    }),
                  ),
                )
              }}
            >
              <div className="cp-grid">
                {fields
                  .filter((k) => k !== 'partner' || carrier === 'Shiprocket')
                  .map((k) => (
                    <label key={k}>
                      {labels[k]}
                      {k === 'awb' ? ' *' : ''}
                      {['ndr', 'failed', 'payment'].includes(k) ? (
                        <select name={k}>
                          <option value="">Unspecified</option>
                          {options(k === 'payment' ? ['Prepaid', 'COD', 'Partial COD'] : ['Yes', 'No'])}
                        </select>
                      ) : (
                        <input
                          name={k}
                          required={k === 'awb'}
                          type={
                            ['charge', 'paid', 'cod'].includes(k)
                              ? 'number'
                              : k === 'asof'
                                ? 'datetime-local'
                                : ['pickup', 'due', 'delivered', 'booked'].includes(k)
                                  ? 'date'
                                  : 'text'
                          }
                          step={['charge', 'paid', 'cod'].includes(k) ? '0.01' : undefined}
                          min={['charge', 'paid', 'cod'].includes(k) ? 0 : undefined}
                          placeholder={k === 'status' ? 'e.g. Delivered, RTO, NDR' : ''}
                        />
                      )}
                    </label>
                  ))}
              </div>
              {formError}
              <button disabled={working} className="primary">
                Save shipment
              </button>
            </form>
          ) : (
            <>
              <div className="cp-row">
                <label>
                  CSV, XLS or XLSX · 6 MB / 10,000 rows
                  <input
                    type="file"
                    accept=".csv,.xls,.xlsx"
                    onChange={(e) => {
                      setFile(e.target.files?.[0])
                      setInspect(undefined)
                      setSheet(0)
                      setHeader(1)
                    }}
                  />
                </label>
                <label>
                  Header row
                  <input
                    type="number"
                    min={1}
                    max={100}
                    value={header}
                    onChange={(e) => {
                      setHeader(+e.target.value)
                      setInspect(undefined)
                    }}
                  />
                </label>
                {inspect && inspect.sheets.length > 1 && (
                  <label>
                    Worksheet
                    <select
                      value={sheet}
                      onChange={(e) => {
                        setSheet(+e.target.value)
                        setInspect(undefined)
                      }}
                    >
                      {inspect.sheets.map((s, i) => (
                        <option key={i} value={i}>
                          {s}
                        </option>
                      ))}
                    </select>
                  </label>
                )}
                <button disabled={!file || working} onClick={() => fileRequest(false)}>
                  {working ? 'Reading…' : 'Read columns'}
                </button>
              </div>
              {inspect && (
                <>
                  <p>
                    Check the first row below. Map dates as DD-MM-YYYY or ISO. Provide a status update date for
                    older snapshots. For Shiprocket, map the actual carrier under Shiprocket partner.
                  </p>
                  <div className="cp-grid">
                    {fields
                      .filter((k) => k !== 'partner' || carrier === 'Shiprocket')
                      .map((k) => (
                        <label key={k}>
                          {labels[k]}
                          {k === 'awb' ? ' *' : ''}
                          <select
                            value={mapping[k] ?? ''}
                            onChange={(e) => {
                              const m = { ...mapping }
                              if (e.target.value === '') delete m[k]
                              else m[k] = Number(e.target.value)
                              setMapping(m)
                            }}
                          >
                            <option value="">Skip column</option>
                            {inspect.headers.map((h, i) => (
                              <option key={i} value={i}>
                                {i + 1}. {h || 'Untitled'}
                              </option>
                            ))}
                          </select>
                          <small>{inspect.sample[mapping[k]] || '—'}</small>
                        </label>
                      ))}
                  </div>
                  <p>
                    Imports retain the full original file, including unmapped columns. Remove unnecessary customer
                    information before uploading.
                  </p>
                </>
              )}
              {formError}
              {inspect && (
                <button
                  className="primary"
                  disabled={working || mapping.awb == null}
                  onClick={() => fileRequest(true)}
                >
                  Save import
                </button>
              )}
            </>
          )}
        </Panel>
      )}
    </section>
  )
}
