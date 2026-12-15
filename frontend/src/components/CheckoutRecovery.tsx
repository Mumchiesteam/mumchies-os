import { useEffect, useState } from 'react'
import { apiBase, apiFetch } from '../services/orders'

type Report = {
  day: string; attempts: number; contacts: number; amount: number; holds: number
  manual?: number; pending?: number; breakdown: number[]
  rows: [string,string,number,number,string][]
}
type Feed = {tracker?: string; days: Report[]}
const money = new Intl.NumberFormat('en-IN', { style: 'currency', currency: 'INR', maximumFractionDigits: 2, minimumFractionDigits: 0 })
const dateLabel = (day: string) => new Date(day + 'T12:00:00+05:30').toLocaleDateString('en-IN', {day:'numeric', month:'short', year:'numeric',timeZone:'Asia/Kolkata'})
const endpoint = apiBase + '/api/v1/checkout-recovery'
const button = 'rounded-lg border border-slate-200 bg-white px-4 py-2 text-sm font-semibold hover:bg-slate-50'
const panel = 'rounded-2xl border border-slate-200 bg-white p-5'
export function CheckoutRecovery({canImport}: {canImport:boolean}) {
  const [feed,setFeed] = useState<Feed>({days:[]})
  const [day,setDay] = useState('')
  const [busy,setBusy] = useState(true)
  const [message,setMessage] = useState('')
  const [error,setError] = useState('')
  const report = feed.days.find(d=>d.day===day) || feed.days[0]
  async function load(file?:File) {
    setBusy(true); setError(''); setMessage('')
    try {
      if (file) {
        const upload = await apiFetch(endpoint,{method:'POST',body:file})
        const result = await upload.json()
        if (!upload.ok) throw new Error(result.detail || 'Import failed.')
        setDay(result.day)
        setMessage(result.duplicate ? 'Already imported. No changes made.' : 'Report imported.')
      }
      const response = await apiFetch(endpoint,{cache:'no-store'})
      if (!response.ok) throw new Error('Unable to load checkout reports. Please retry.')
      setFeed(await response.json())
    } catch (e) {setError((e as Error).message)}
    finally {setBusy(false)}
  }
  useEffect(()=>{void load()},[])
  const tracker = feed.tracker && /^[-\w]+$/.test(feed.tracker) ? 'https://docs.google.com/spreadsheets/d/'+feed.tracker+'/edit' : null
  return <section className="mx-auto max-w-7xl space-y-5 py-5 text-slate-800">
    <header className="flex flex-wrap items-center justify-between gap-3">
      <div><p className="text-xs font-semibold uppercase tracking-widest text-violet-700">PayU + Shopify</p>
      <h2 className="text-2xl font-bold">Checkout recovery</h2>
      <p className="text-sm text-slate-500">Daily email snapshots · Latest report {feed.days[0] ? dateLabel(feed.days[0].day) : '—'}</p></div>
      <div className="flex flex-wrap items-center gap-2">
        <button disabled={busy} className={button} onClick={()=>void load()}>Refresh</button>
        {canImport && <label className={button+' cursor-pointer'}>Import daily XLSX<input type="file" className="sr-only" disabled={busy} accept=".xlsx" onChange={e=>{const file=e.target.files?.[0];e.target.value='';if(file)void load(file)}}/></label>}
        {tracker && <a className="rounded-lg bg-violet-700 px-4 py-2 text-sm font-semibold text-white" href={tracker} target="_blank" rel="noreferrer">Open central tracker ↗</a>}
      </div>
    </header>
    {error && <p role="alert" className="rounded-lg bg-rose-50 p-3 text-rose-800">{error}</p>}
    <p role="status" className="text-sm text-teal-800">{busy?'Loading reports…':message}</p>
    {!report && !error && !busy && <p>No reports yet. An admin can import the original daily email attachment.</p>}
    {report && <>
      <div className="flex flex-wrap items-center justify-between gap-2">
        <label className="text-sm font-semibold">Report date <select className={button} value={report.day} onChange={e=>setDay(e.target.value)}>{feed.days.map(d=><option key={d.day} value={d.day}>{dateLabel(d.day)}</option>)}</select></label>
        <span className="text-xs text-slate-500">Refresh checks imported reports. New emails require an XLSX import.</span>
      </div>
      <div className="grid grid-cols-2 gap-3 lg:grid-cols-5">{[
        ['Payment attempts',report.attempts],['Payment success',report.attempts?(100*report.breakdown[0]/report.attempts).toFixed(1)+'%':'—'],
        ['Follow-up candidates',report.contacts],['Potential value',money.format(report.amount)],['Review / pending', report.manual===undefined?report.holds:report.manual+' / '+report.pending]
      ].map(([label,value])=><div key={label} className={panel}><p className="text-xs font-medium text-slate-500">{label}</p><p className="mt-2 text-2xl font-bold tabular-nums">{value}</p></div>)}</div>
      <div className={panel}><div className="mb-3 flex flex-wrap gap-x-6 gap-y-1 text-sm">{['Captured','Dropped','Bounced','Failed','Pending / other'].map((name,i)=><span key={name}>{name} <b>{report.breakdown[i]}</b></span>)}</div>
        <div className="flex h-2 overflow-hidden rounded-full bg-slate-100">{report.breakdown.map((value,i)=><div key={i} className={['bg-teal-600','bg-violet-500','bg-amber-400','bg-rose-500','bg-slate-400'][i]} style={{width:100*value/(report.attempts||1)+'%'}}/>)}</div>
      </div>
      <div className="grid gap-4 lg:grid-cols-3">
        <div className={panel+' lg:col-span-2'}><h3 className="font-bold">Customer follow-up · {report.contacts}</h3>
          <p className="my-3 rounded-lg bg-amber-50 p-3 text-sm text-amber-900">These customers had no matching order at report time. Check Shopify and the central tracker before calling. Record outcomes in the tracker.</p>
          <div className="overflow-auto"><table className="w-full whitespace-nowrap text-left text-sm"><thead className="text-xs text-slate-500"><tr>{['Time (IST)','Mobile ending','Last status','Attempts','Value'].map(h=><th key={h} className="p-2">{h}</th>)}</tr></thead>
          <tbody>{report.rows.map(([time,last,statusAmount,attempts,status],i)=><tr key={i} className="border-t border-slate-100">{[time,'•••• '+last,status,attempts,money.format(statusAmount)].map((cell,k)=><td key={k} className="p-2 tabular-nums">{cell}</td>)}</tr>)}</tbody></table></div>
          {!report.rows.length && <p className="py-4 text-sm">No follow-up candidates for this date.</p>}
        </div>
        <aside className={panel}><h3 className="font-bold">Daily reports</h3><p className="my-2 text-xs text-slate-500">Select a date to see its candidates and potential value.</p>
          <div className="max-h-96 overflow-y-auto">{feed.days.map(d=><button key={d.day} aria-pressed={d.day===report.day} onClick={()=>setDay(d.day)} className={'flex w-full items-center justify-between rounded-lg p-3 text-sm '+(d.day===report.day?'bg-violet-50 text-violet-800':'hover:bg-slate-50')}><span className="text-left">{dateLabel(d.day)}<small className="block">{d.contacts} candidates</small></span><b>{money.format(d.amount)}</b></button>)}</div>
          <p className="mt-4 text-xs text-slate-500">Potential value excludes holds and is not recovered revenue. Calls and outcomes are maintained in the central tracker.</p>
        </aside>
      </div>
    </>}
  </section>
}
