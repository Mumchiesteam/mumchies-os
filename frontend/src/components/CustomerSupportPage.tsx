import { useCallback, useEffect, useRef, useState } from 'react'
import { apiBase, apiFetch } from '../services/orders'

type Filter = 'open' | 'no_action_required' | 'resolved' | 'auto_replied' | 'would_send'
type Item = {id:string; provider:string; remote_id:string; thread_id:string; mailbox:string; sender:string|null; subject:string|null; excerpt:string|null; order_number:string|null; reason:string; status:string; created_at:string; updated_at:string; resolved_by:string|null; resolution:string|null}
type Payload = {mode:string;counts:Record<string,number>;items:Item[];page_size:number;health:Record<string,{value:string;time:string|null}>}
const title=(value:string)=>value.replace(/_/g,' ').replace(/^\w/,c=>c.toUpperCase())
const date=(value:string|null)=>value?new Intl.DateTimeFormat('en-IN',{dateStyle:'medium',timeStyle:'short',timeZone:'Asia/Kolkata'}).format(new Date(value)):'—'

export function CustomerSupportPage(){
  const [filter,setFilter]=useState<Filter>('open')
  const [page,setPage]=useState(1)
  const [data,setData]=useState<Payload|null>(null)
  const [error,setError]=useState('')
  const [loading,setLoading]=useState(false)
  const [selected,setSelected]=useState<Item|null>(null)
  const viewer=useRef<HTMLDialogElement>(null)
  useEffect(()=>{
    const dialog=viewer.current
    if(!selected||!dialog)return
    dialog.showModal()
    dialog.scrollTop=0
    return ()=>dialog.close()
  },[selected])
  const [note,setNote]=useState('')
  const [saving,setSaving]=useState(false)
  const refresh=useCallback(async()=>{
    setLoading(true)
    try{
      const response=await apiFetch(apiBase+'/api/v1/customer-support?status='+filter+'&page='+page)
      if(!response.ok) throw new Error('Unable to load the support queue.')
      setData(await response.json());setError('')
    }catch(e){setError((e as Error).message)}finally{setLoading(false)}
  },[filter,page])
  useEffect(()=>{void refresh()},[refresh])
  const resolve=async()=>{
    if(!selected||!note.trim())return
    setSaving(true)
    try{
      const response=await apiFetch(apiBase+'/api/v1/customer-support/'+selected.id+'/resolve',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({note:note.trim()})})
      if(!response.ok)throw new Error('Could not mark this escalation resolved.')
      setSelected(null);setNote('');await refresh()
    }catch(e){setError((e as Error).message)}finally{setSaving(false)}
  }
  const move=async(item:Item)=>{
    if(saving||loading)return
    setSaving(true)
    try{
      const action=item.status==='open'?'no-action':'restore'
      const response=await apiFetch(apiBase+'/api/v1/customer-support/'+item.id+'/'+action,{method:'POST'})
      if(!response.ok)throw new Error(response.status===409?'Another user moved this item. Refresh the queue.':'Unable to move this item. Please refresh.')
      if(selected?.id===item.id){setSelected(null);setNote('')}
      setData(null)
      if(page>1&&data?.items.length===1)setPage(page-1)
      else await refresh()
    }catch(e){setError((e as Error).message)}finally{setSaving(false)}
  }
  const tabs:Filter[]=['open','no_action_required','resolved','auto_replied']
  if(data?.mode==='test')tabs.push('would_send')
  return <div className="space-y-4">
    <div className="flex flex-wrap items-start justify-between gap-3">
      <div><h2 className="text-xl font-semibold text-slate-900">Customer Support</h2><p className="text-sm text-slate-500">No action required moves a message out of Open without sending a reply or deleting the email. OS removes all cases 10 days after receipt, including open cases.</p></div>
      <button onClick={()=>void refresh()} className="rounded-lg border px-4 py-2 text-sm" disabled={loading||saving}>{loading?'Loading…':'Refresh'}</button>
    </div>
    {data&&data.mode!=='live'&&<div className="rounded-lg bg-amber-50 p-3 text-sm text-amber-900">Automatic sending is {data?.mode==='test'?'in test mode':'disabled'}. Customer email sending is not enabled.</div>}
    <div className="grid gap-3 sm:grid-cols-4">
      {['health_zoho','health_gmail','digest_health','worker_health'].map((key,i)=><div key={key} className="rounded-xl border bg-white p-3"><p className="text-xs text-slate-500">{['Zoho inbox','Gmail inbox','Daily escalation email','Scheduled worker'][i]}</p><p className="text-sm font-semibold">{title(data?.health[key]?.value||'not connected')}</p><p className="text-xs text-slate-500">{date(data?.health[key]?.time||null)}</p></div>)}
    </div>
    <div className="flex flex-wrap gap-2">
      {tabs.map(tab=><button key={tab} disabled={saving||loading} className={'rounded-full px-4 py-2 text-sm '+(filter===tab?'bg-slate-900 text-white':'bg-slate-100 text-slate-700')} onClick={()=>{if(tab!==filter||page!==1)setData(null);setFilter(tab);setPage(1);setSelected(null)}}>{title(tab==='open'?'open_escalations':tab)} ({data?.counts[tab]||0})</button>)}
    </div>
    {error&&<div role="alert" className="rounded-lg bg-red-50 p-3 text-sm text-red-800">{error}</div>}
    <div className="overflow-x-auto rounded-xl border bg-white">
      <table className="w-full min-w-[980px] table-fixed text-left text-sm"><colgroup>{[12,17,8,30,19,14].map(w=><col key={w} style={{width:w+'%'}}/>)}</colgroup><thead className="bg-slate-50 text-xs text-slate-500"><tr><th className="p-3">Received</th><th className="p-3">Sender email</th><th className="p-3">Mailbox</th><th className="p-3">Subject / order</th><th className="p-3">Reason</th><th className="p-3">Action</th></tr></thead><tbody>
      {data?.items.map(item=><tr key={item.id} className="border-t"><td className="p-3">{date(item.created_at)}</td><td className="p-3"><p className="break-all">{item.sender||'—'}</p></td><td className="p-3 break-words">{item.mailbox.split('@')[0]}</td><td className="p-3"><p className="line-clamp-2 break-words" title={item.subject||''}>{item.subject||'—'}</p><p className="text-xs text-slate-500">{item.order_number||'No verified order'}</p></td><td className="p-3 break-words">{title(item.reason)}</td><td className="p-3"><button className="rounded-md border px-3 py-1 text-xs" onClick={()=>{setSelected(item);setNote('')}}>View</button>{(item.status==='open'||item.status==='no_action_required')&&<button type="button" disabled={saving||loading} className="mt-1 block rounded-md border px-3 py-2 text-xs text-slate-700 hover:bg-slate-100 disabled:opacity-40" onClick={()=>void move(item)}>{item.status==='open'?'No action required':'Restore to Open'}</button>}</td></tr>)}
      {!loading&&!data?.items.length&&<tr><td colSpan={6} className="p-8 text-center text-slate-500">No {title(filter).toLowerCase()} items.</td></tr>}
      </tbody></table>
    </div>
    <div className="flex items-center justify-end gap-2 text-sm"><button className="rounded border px-3 py-1 disabled:opacity-40" disabled={saving||loading||page<=1} onClick={()=>setPage(p=>p-1)}>Previous</button><span>Page {page}</span><button className="rounded border px-3 py-1 disabled:opacity-40" disabled={saving||loading||page*(data?.page_size||50)>=(data?.counts[filter]||0)} onClick={()=>setPage(p=>p+1)}>Next</button></div>
    <dialog ref={viewer} aria-labelledby="email-title" onCancel={e=>{e.preventDefault();if(!saving)setSelected(null)}} className="fixed inset-0 m-auto max-h-[88dvh] w-[94vw] max-w-2xl overflow-y-auto overscroll-contain rounded-xl bg-white p-0 text-slate-900 shadow-xl backdrop:bg-slate-900/50">
    {selected&&<section className="space-y-3 px-5 pb-5 break-words">
      <div className="sticky top-0 flex items-start justify-between gap-3 border-b bg-white py-4"><h3 id="email-title" className="max-h-24 overflow-auto font-semibold">{selected.subject||'Support item'}</h3><button disabled={saving} className="rounded-md border px-3 py-1 text-sm" onClick={()=>setSelected(null)}>Close</button></div>
      <p className="text-sm"><strong>Reason:</strong> {title(selected.reason)}</p>
      <p className="text-sm"><strong>Reply from:</strong> {selected.mailbox} · <strong>Customer:</strong> {selected.sender||'Unverified'}</p>
      {error&&<p role="alert" className="text-sm text-red-700">{error}</p>}
      {!selected.excerpt&&<p className="text-sm text-slate-500">No message text stored. Check the original mailbox.</p>}
      {selected.excerpt&&<div className="whitespace-pre-wrap break-words rounded-lg bg-slate-50 p-3 text-sm">{selected.excerpt}</div>}
      {selected.status==='open'&&<><p className="text-sm text-slate-600">Resolve the customer's issue and reply in the original mailbox. Verify any order-specific details in Shopify.</p><label className="block text-sm">Resolution notes<textarea className="mt-1 w-full rounded-lg border p-2" value={note} onChange={e=>setNote(e.target.value)} rows={3} maxLength={2000}/></label><button className="rounded-md bg-slate-900 px-4 py-2 text-sm text-white disabled:opacity-40" disabled={saving||!note.trim()} onClick={()=>void resolve()}>{saving?'Saving…':'Mark resolved'}</button></>}
      {selected.resolution&&<p className="text-sm"><strong>{selected.status==='no_action_required'?'Moved by':'Resolution by'} {selected.resolved_by}:</strong> {selected.resolution}</p>}
    </section>}
    </dialog>
  </div>
}
