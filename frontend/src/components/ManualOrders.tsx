import { useEffect, useState } from 'react'
import { apiBase, apiFetch, readableApiError } from '../services/orders'

type Product = { id: string; name: string; sku: string | null; price: string; stock: number | null }
type Line = Product & { quantity: number }

// Keep the variant/pack information while dropping long merchandising copy.
export function compactProductName(name: string): string {
  const [title, ...variant] = name.split(' / ')
  const short = title.split(/\s+(?:–|—)\s+|\s*\|\s*/)[0].trim()
  return [short || title, ...variant].join(' / ')
}
type RecordRow = { reference: string; payment: string; state: string; total: string; link_url: string | null; order_name: string | null; created_at: string }
type Quote = { total: string; tax: string }
const field = 'w-full rounded-lg border border-slate-300 px-3 py-2 text-sm'
const button = 'rounded-lg border border-slate-300 px-3 py-2 text-sm font-semibold disabled:opacity-40'
const primary = 'rounded-lg bg-orange-600 px-4 py-2 text-sm font-bold text-white disabled:opacity-40'
const states = ['Andaman and Nicobar Islands','Andhra Pradesh','Arunachal Pradesh','Assam','Bihar','Chandigarh','Chhattisgarh','Dadra and Nagar Haveli and Daman and Diu','Delhi','Goa','Gujarat','Haryana','Himachal Pradesh','Jammu and Kashmir','Jharkhand','Karnataka','Kerala','Ladakh','Lakshadweep','Madhya Pradesh','Maharashtra','Manipur','Meghalaya','Mizoram','Nagaland','Odisha','Puducherry','Punjab','Rajasthan','Sikkim','Tamil Nadu','Telangana','Tripura','Uttar Pradesh','Uttarakhand','West Bengal']

async function request<T>(path = '', body?: unknown): Promise<T> {
  const response = await apiFetch(apiBase + '/api/v1/manual-orders' + path, body === undefined ? {} : {
    method: 'POST', headers: {'Content-Type':'application/json'}, body: JSON.stringify(body),
  })
  const data = await response.json()
  if (!response.ok) throw new Error(readableApiError(data))
  return data as T
}

export default function ManualOrders({ close, changed }: { close: () => void; changed: () => void }) {
  const [customer, setCustomer] = useState({name:'', email:'', phone:'', address1:'', address2:'', city:'', state:'', pincode:''})
  const [query, setQuery] = useState('')
  const [products, setProducts] = useState<Product[]>([])
  const [lines, setLines] = useState<Line[]>([])
  const [shipping, setShipping] = useState('')
  const [payment, setPayment] = useState<'cod'|'prepaid'>('cod')
  const [gateway, setGateway] = useState(false)
  const [shopifyReady, setShopifyReady] = useState(false)
  const [quote, setQuote] = useState<Quote | null>(null)
  const [recent, setRecent] = useState<RecordRow[]>([])
  const [busy, setBusy] = useState(false)
  const [submitted, setSubmitted] = useState(false)
  const [error, setError] = useState('')
  const [result, setResult] = useState<RecordRow | null>(null)
  const [requestId] = useState(() => crypto.randomUUID())
  const refresh = async () => setRecent(await request<RecordRow[]>())
  useEffect(() => {
    void request<{razorpay:boolean;missing_scopes:string[]}>('/config').then(r => {
      setGateway(r.razorpay); setShopifyReady(r.missing_scopes.length===0)
      if(r.missing_scopes.length) setError('Shopify app needs permissions: '+r.missing_scopes.join(', '))
    }).catch(e => setError(e.message))
    void refresh().catch(e => setError(e.message))
  }, [])
  const payload = { ...customer, items: lines.map(l => ({variant_id:l.id,quantity:l.quantity})), shipping, payment }
  const act = async (fn: () => Promise<void>) => {
    setBusy(true); setError('')
    try { await fn() } catch (e) { setError((e as Error).message) } finally { setBusy(false) }
  }
  const search = () => act(async () => setProducts(await request<Product[]>('/products?q=' + encodeURIComponent(query))))
  const change = (key: keyof typeof customer, value: string) => { setCustomer(c=>({...c,[key]:value})); setQuote(null) }
  const ready = !!(shopifyReady && customer.name && customer.email && customer.phone && customer.address1 && customer.city && customer.state && customer.pincode && lines.length && shipping !== '' && (payment==='cod'||gateway))
  const verify = (r: RecordRow) => act(async () => {
    const value = await request<RecordRow>('/' + encodeURIComponent(r.reference) + '/verify', {})
    setResult(value); await refresh(); if (value.state==='created') changed()
  })
  return <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/40 p-3" role="dialog" aria-modal="true" aria-label="Create manual order">
    <div className="max-h-[94vh] w-full max-w-3xl overflow-auto rounded-xl bg-white p-5 shadow-xl">
      <div className="mb-4 flex items-center justify-between"><h2 className="text-xl font-bold">Create order</h2><button className={button} disabled={busy} onClick={close}>Close</button></div>
      {error && <p role="alert" className="mb-3 rounded bg-rose-50 p-3 text-sm text-rose-800">{error}</p>}
      {result && <div className="mb-3 rounded bg-slate-100 p-3 text-sm"><strong>{result.order_name || result.reference}</strong> · {result.state.replaceAll('_',' ')} · ₹{result.total}
        {result.link_url && <p><a className="break-all text-blue-700 underline" href={result.link_url} target="_blank" rel="noreferrer">{result.link_url}</a></p>}
        {result.state==='awaiting_payment' && <button className={button} disabled={busy} onClick={()=>void verify(result)}>Verify payment</button>}
      </div>}
      <fieldset disabled={busy||submitted} className="space-y-4 disabled:opacity-70">
        <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
          {([['name','Customer name *'],['email','Email *'],['phone','Phone (+91) *'],['address1','Shipping address *'],['address2','Address line 2 (optional)'],['city','City *'],['pincode','PIN code *']] as const).map(([key,label])=><label key={key} className="text-sm font-medium">{label}<input className={field} value={customer[key]} onChange={e=>change(key,e.target.value)} /></label>)}
          <label className="text-sm font-medium">State *<select className={field} value={customer.state} onChange={e=>change('state',e.target.value)}><option value="">Select state</option>{states.map(s=><option key={s}>{s}</option>)}</select></label>
        </div>
        <p className="text-xs text-slate-500">Billing address is the shipping address.</p>
        <section>
          <h3 className="mb-2 font-bold">Products *</h3>
          <div className="flex gap-2"><input className={field} placeholder="Search Shopify product title" value={query} onChange={e=>setQuery(e.target.value)} onKeyDown={e=>{if(e.key==='Enter') void search()}}/><button className={button} disabled={query.trim().length<2} onClick={()=>void search()}>Search</button></div>
          <div className="max-h-48 overflow-auto">{products.map(p=>{const added=lines.some(l=>l.id===p.id);return <div key={p.id} className="flex items-center gap-2 border-b border-slate-200 px-2 py-2 text-sm"><div className="min-w-0 flex-1"><span className="block font-medium" title={p.name}>{compactProductName(p.name)}</span><span className="text-xs text-slate-500">₹{p.price}</span></div><button type="button" aria-label={added ? 'Added '+p.name : 'Add '+p.name} disabled={added} className={button+' shrink-0 '+(added?'text-emerald-700':'text-orange-700')} onClick={()=>{setLines(a=>a.some(l=>l.id===p.id)?a:[...a,{...p,quantity:1}]);setQuote(null)}}>{added?'✓ Added':'+ Add'}</button></div>})}</div>
          {lines.map(l=><div key={l.id} className="flex items-center gap-2 border-b py-2 text-sm"><span className="min-w-0 flex-1" title={l.name}>{compactProductName(l.name)} · ₹{l.price}</span><input aria-label={'Quantity for '+l.name} className="w-20 rounded border p-2" type="number" min={1} max={100} value={l.quantity} onChange={e=>{setLines(a=>a.map(x=>x.id===l.id?{...x,quantity:Math.max(1,Math.min(100,Math.trunc(Number(e.target.value)||1)))}:x));setQuote(null)}}/><button className={button} onClick={()=>{setLines(a=>a.filter(x=>x.id!==l.id));setQuote(null)}}>Remove</button></div>)}
        </section>
        <div className="grid gap-3 sm:grid-cols-2">
          <label className="text-sm font-medium">Shipping charge (₹) *<input className={field} type="number" min="0" step="0.01" value={shipping} onChange={e=>{setShipping(e.target.value);setQuote(null)}}/></label>
          <label className="text-sm font-medium">Payment *<select className={field} value={payment} onChange={e=>{setPayment(e.target.value as 'cod'|'prepaid');setQuote(null)}}><option value="cod">Full COD — manual exception</option><option value="prepaid">Prepaid — Razorpay</option></select></label>
        </div>
        {payment==='prepaid' && <p className="text-sm text-amber-800">{gateway?'A Shopify draft is created until payment is verified.':'Razorpay live credentials are not configured. Prepaid creation is disabled.'}</p>}
        {payment==='cod' && <p className="text-xs text-slate-500">Full COD is an authorized manual exception; website partial COD rules are unchanged.</p>}
        <button className={button} disabled={!ready} onClick={()=>void act(async()=>setQuote(await request<Quote>('/quote',payload)))}>Calculate total</button>
        {quote && <div className="rounded bg-slate-50 p-3"><p className="text-sm">Shopify calculated tax: ₹{quote.tax}</p><p className="text-lg font-bold">Total ₹{quote.total}</p><button className={primary} onClick={()=>void act(async()=>{
          if(!window.confirm('Create this '+payment.toUpperCase()+' order for ₹'+quote.total+'?')) return
          setSubmitted(true)
          try { const value = await request<RecordRow>('',{...payload,request_id:requestId,expected_total:quote.total});setResult(value);if(value.state==='created') changed() }
          finally { await refresh() }
        })}>{payment==='cod'?'Create COD order':'Create draft & payment link'}</button></div>}
      </fieldset>
      {submitted && <p className="mt-3 text-xs text-slate-500">Check the result and recent requests before opening another form. Never recreate an uncertain submission.</p>}
      <section className="mt-5 border-t pt-4">
        <div className="flex items-center justify-between"><h3 className="font-bold">Recent manual orders</h3><button className={button} disabled={busy} onClick={()=>void act(refresh)}>Refresh</button></div>
        {recent.map(r=><div className="border-b py-2 text-sm" key={r.reference}><div className="font-semibold">{r.order_name||r.reference} · ₹{r.total} · {r.payment.toUpperCase()}</div><div>{r.state.replaceAll('_',' ')} · {r.created_at} UTC</div>{r.link_url && <a className="break-all text-blue-700 underline" href={r.link_url} target="_blank" rel="noreferrer">{r.link_url}</a>}{r.state==='awaiting_payment' && <button className={button+' ml-2'} disabled={busy} onClick={()=>void verify(r)}>Verify payment</button>}{!['created','awaiting_payment'].includes(r.state) && <p className="text-xs text-amber-800">Check the Shopify/Razorpay dashboard before retrying.</p>}</div>)}
      </section>
    </div>
  </div>
}
