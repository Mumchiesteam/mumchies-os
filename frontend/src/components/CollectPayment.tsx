import { useEffect, useRef, useState } from 'react'
import { apiBase, apiFetch, readableApiError } from '../services/orders'

type Payment = { reference: string; name: string; phone: string; email: string; comments: string; amount: number; state: string; link_url: string | null; amount_paid: number; payment_id: string | null; payment_at: string | null; checked_at: string | null; created_at: string }
const empty = { name: '', phone: '', email: '', amount: '', comments: '' }
const field = 'mt-1 w-full rounded-lg border border-slate-300 px-3 py-2 text-sm'
const button = 'rounded-lg border border-slate-300 px-3 py-2 text-sm font-semibold disabled:opacity-40'
const primary = 'rounded-lg bg-orange-600 px-4 py-2.5 text-sm font-bold text-white disabled:opacity-40'
const money = (paise: number) => '₹' + (paise / 100).toLocaleString('en-IN', { maximumFractionDigits: 2 })
const date = (value: string) => new Date(value).toLocaleString('en-IN', { timeZone: 'Asia/Kolkata' })

async function request<T>(path = '', body?: unknown): Promise<T> {
  const r = await apiFetch(apiBase + '/api/v1/collect-payments' + path, body === undefined ? {} : {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)})
  const data = await r.json()
  if (!r.ok) throw new Error(readableApiError(data))
  return data as T
}

export default function CollectPayment({ close }: { close: () => void }) {
  const [form, setForm] = useState(empty)
  const [rows, setRows] = useState<Payment[]>([])
  const [connected, setConnected] = useState(false)
  const [busy, setBusy] = useState(false)
  const locked = useRef(false)
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')
  const [requestId, setRequestId] = useState(() => crypto.randomUUID())
  const [hasMore, setHasMore] = useState(false)
  const [selected, setSelected] = useState<string | null>(null)
  const refresh = async () => { const page = await request<Payment[]>(); setRows(page); setHasMore(page.length===50) }
  useEffect(() => {
    void request<{connected:boolean}>('/config').then(v=>{setConnected(v.connected);if(!v.connected)setError('Razorpay is not connected.')}).catch(e=>setError(e.message))
    void refresh().catch(e=>setError(e.message))
  }, [])
  const act = async (fn: () => Promise<void>) => {
    if (locked.current) return
    locked.current = true; setBusy(true); setError(''); setNotice('')
    try { await fn() } catch(e) { setError((e as Error).message) }
    finally { locked.current = false; setBusy(false) }
  }
  const ready = connected && form.name.trim().length>=2 && /^(?:\+91)?[6-9][0-9]{9}$/.test(form.phone.trim()) && (!form.email.trim() || /^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(form.email.trim())) && /^\d+(?:\.\d{1,2})?$/.test(form.amount) && Number(form.amount)>=1 && Number(form.amount)<=1000000
  const generate = () => act(async () => {
    try {
      const row = await request<Payment>('', {...form,request_id:requestId})
      setSelected(row.reference)
      if (row.link_url) { setForm(empty); setRequestId(crypto.randomUUID()); setNotice('Payment link generated. Copy or share it when ready.') }
      else setNotice('Request needs reconciliation. Check payment history before retrying.')
    } finally { await refresh() }
  })
  const check = (row: Payment) => act(async () => {
    const value = await request<Payment>('/'+encodeURIComponent(row.reference)+'/verify', {})
    setRows(old=>old.map(r=>r.reference===value.reference?value:r)); setSelected(value.reference)
    setNotice(value.state==='paid'?'Payment verified by Razorpay. Reconcile any existing COD order manually.':'Current Razorpay status: '+value.state.replaceAll('_',' '))
  })
  const copy = (row: Payment) => act(async () => {
    if (!row.link_url) return
    await navigator.clipboard.writeText(row.link_url);setNotice('Payment link copied.')
  })
  return <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/40 p-3" role="dialog" aria-modal="true" aria-label="Collect Payment">
    <div className="max-h-[94vh] w-full max-w-3xl overflow-auto rounded-xl bg-white p-5 shadow-xl">
      <div className="mb-4 flex items-center justify-between gap-2"><h2 className="text-xl font-bold">Collect Payment</h2><button className={button} disabled={busy} onClick={close}>Close</button></div>
      <p className="mb-3 text-sm text-slate-600">{connected?'Razorpay connected':'Razorpay connection not verified'} · Standalone payment — no Shopify order is created.</p>
      <p className="mb-3 rounded-lg bg-amber-50 p-3 text-sm text-amber-900">For COD or partial COD conversion, manually reconcile the existing Shopify order and courier COD amount before dispatch. Payment collection alone does not change either.</p>
      {error && <p role="alert" className="mb-3 rounded bg-rose-50 p-3 text-sm text-rose-800">{error}</p>}
      {notice && <p role="status" className="mb-3 rounded bg-emerald-50 p-3 text-sm text-emerald-800">{notice}</p>}
      <form onSubmit={e=>{e.preventDefault();if(ready&&!busy)void generate()}}>
        <fieldset disabled={busy} className="grid grid-cols-1 gap-3 sm:grid-cols-2">
          {([{key:'name',label:'Customer name *',type:'text',required:true,max:100},{key:'phone',label:'Phone (+91) *',type:'tel',required:true,max:13},{key:'email',label:'Email (optional)',type:'email',required:false,max:254},{key:'amount',label:'Amount (₹) *',type:'number',required:true,max:undefined}] as const).map(f=><label key={f.key} className="text-sm font-medium">{f.label}<input className={field} type={f.type} required={f.required} maxLength={f.max} min={f.key==='amount'?1:undefined} max={f.key==='amount'?1000000:undefined} step={f.key==='amount'?'0.01':undefined} value={form[f.key]} onChange={e=>setForm(old=>({...old,[f.key]:e.target.value}))}/></label>)}
          <label className="text-sm font-medium sm:col-span-2">Comments (optional)<textarea className={field} rows={2} maxLength={240} placeholder="e.g. Order #334484 – COD to prepaid conversion" value={form.comments} onChange={e=>setForm(old=>({...old,comments:e.target.value}))}/><span className="block text-xs font-normal text-slate-500">Visible in the Razorpay payment description. Do not enter sensitive information.</span></label>
          <div className="sm:col-span-2"><button type="submit" className={primary} disabled={!ready||busy}>Generate Payment Link</button></div>
        </fieldset>
      </form>
      <section className="mt-5 border-t pt-4">
        <div className="mb-3 flex items-center justify-between"><h3 className="font-bold">Payment history</h3><button className={button} disabled={busy} onClick={()=>void act(refresh)}>Refresh</button></div>
        {rows.length===0 && <p className="text-sm text-slate-500">No payment links yet.</p>}
        {rows.map(r=><div key={r.reference} className={'mb-2 rounded-lg border p-3 text-sm '+(selected===r.reference?'border-orange-300 bg-orange-50/30':'border-slate-200')}>
          <div className="flex flex-wrap items-center gap-2"><strong>{r.name}</strong><span className="text-slate-500">{r.phone}</span><strong className="ml-auto">{money(r.amount)}</strong><span className={'rounded px-2 py-1 text-xs font-bold '+(r.state==='paid'?'bg-emerald-100 text-emerald-800':r.state==='pending'?'bg-amber-100 text-amber-800':'bg-slate-100 text-slate-700')}>{r.state.replaceAll('_',' ')}</span></div>
          <p className="break-words text-slate-600">{r.comments||'Standalone collection'}</p>
          <p className="text-xs text-slate-500">{date(r.created_at)} IST · {r.reference}</p>
          {r.email && <p className="break-all text-xs text-slate-500">{r.email}</p>}
          {r.amount_paid>0 && <p className="mt-1">Received: {money(r.amount_paid)}{r.payment_id?' · '+r.payment_id:''}{r.payment_at?' · '+date(r.payment_at)+' IST':''}</p>}
          {r.checked_at && <p className="text-xs text-slate-500">Checked {date(r.checked_at)} IST</p>}
          {r.state==='creating' && <p className="text-amber-800">Creation needs reconciliation. Do not generate another link for this payment.</p>}
          {r.link_url && <p className="mt-1 break-all text-xs text-slate-600">{r.link_url}</p>}
          <div className="mt-2 flex flex-wrap gap-2">
            {r.link_url && r.state==='pending' && <><button className={button} disabled={busy} onClick={()=>void copy(r)}>Copy link</button><a className={button+' text-emerald-700'} href={'https://wa.me/'+r.phone.replace(/\D/g,'')+'?text='+encodeURIComponent('Hello '+r.name+', please pay '+money(r.amount)+' to Mumchies using this secure link: '+r.link_url)} target="_blank" rel="noreferrer">Share via WhatsApp</a></>}
            <button className={button} disabled={busy} onClick={()=>void check(r)}>Check Payment</button>
          </div>
        </div>)}
        {hasMore && <button className={button} disabled={busy} onClick={()=>void act(async()=>{const next=await request<Payment[]>('?offset='+rows.length);setRows(old=>[...old,...next.filter(r=>!old.some(v=>v.reference===r.reference))]);setHasMore(next.length===50)})}>Load older links</button>}
      </section>
    </div>
  </div>
}
