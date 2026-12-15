import { renderToStaticMarkup } from 'react-dom/server'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { copyVisibleOrderNumber, headings, NDRPage, NDRTable, ndrSemanticCells, ndrTrackingHref, ndrTrackingUrl } from './components/NDRPage'
import type { NDRCase } from './services/ndr'
import { actOnNDR, getNDRAnalytics, getNDRCases, type NDRSummary } from './services/ndr'
import { kpiButtonClass, shopifyPresentation, toggleKpi } from './utils/ndrView'

afterEach(() => vi.restoreAllMocks())

describe('NDR operations module', () => {
  it('renders dashboard, filters, grid columns and import-only refresh', () => {
    const html = renderToStaticMarkup(<NDRPage />)
    for (const text of ['NDR Dashboard','Refresh Data','Last successful import','Search order, AWB, customer or phone','Order Number','AWB','Product','Customer','Phone','Courier','Current Status','Failure Reason','Recommended Action','Ageing','Last Update','Actions']) expect(html).toContain(text)
    expect(headings).not.toContain('Priority')
    expect(html).not.toContain('Assigned To')
    expect(html).not.toContain('Sync Now')
    expect(html).toContain('aria-label="NDR views"')
    expect(html).toContain('aria-selected="true"')
    expect(html.match(/Active NDR/g)?.length).toBe(1)
    expect(html.match(/Resolution Analytics/g)?.length).toBe(1)
    expect(html).not.toContain('Analytics period')
  })
  it('loads the resolution analytics period without unrelated endpoints', async()=>{
    const fetchMock=vi.spyOn(globalThis,'fetch').mockResolvedValue(new Response('{}',{status:200,headers:{'Content-Type':'application/json'}}))
    await getNDRAnalytics('7d');expect(String(fetchMock.mock.calls[0][0])).toContain('/ndr/analytics?period=7d')
  })
  it('copies only the visible Shopify order number',async()=>{const write=vi.fn().mockResolvedValue(undefined);await copyVisibleOrderNumber('#323027',write);expect(write).toHaveBeenCalledWith('323027')})
  it('maps every header to its semantic row value in the same order', () => {
    const item={priority:'medium',order_number:'323027',awb:'SF36981898586',products:[{product_name:'Dry Fruit Ladoo',quantity:1,price:499}],customer_name:'Ankita',customer_phone:'9999999999',courier_name:'Shadowfax',provider:'shadowfax',current_status:'courier_pending',failure_reason:'Attempted But Not Delivered',recommended_action:'Call customer',ageing_hours:350,last_provider_update_at:'2026-08-10T12:17:00Z'} as NDRCase
    const mapped=Object.fromEntries(ndrSemanticCells(item).map((value,index)=>[headings[index],value]))
    expect(mapped).toMatchObject({'Order Number':'#323027','AWB':'SF36981898586','Product':'Dry Fruit La…','Customer':'Ankita','Courier':'Shadowfax','Current Status':'courier pending','Failure Reason':'Attempted But Not Delivered','Recommended Action':'Call customer','Ageing':'14d 14h'})
    expect(headings.at(-1)).toBe('Actions')
  })
  it('uses only the persisted action endpoint', async () => {
    const fetchMock = vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response('{}', { status: 200, headers: { 'Content-Type': 'application/json' } }))
    await actOnNDR('case-1', { action:'resolve', note:'Done' })
    expect(String(fetchMock.mock.calls[0][0])).toContain('/ndr/cases/case-1/actions')
    expect(String(fetchMock.mock.calls[0][0])).not.toContain('/ndr/sync')
  })
  it('keeps AWB tracking links and payment badges tied to API facts', () => {
    const item={awb:'SF123',provider_tracking_url:null,tracking_url:'https://tracking.example/SF123',payment_type:'COD',latest_tracking_status:'Out for delivery',products:[]} as unknown as NDRCase
    expect(ndrTrackingUrl(item)).toBe('https://tracking.example/SF123')
    expect(ndrTrackingUrl({...item,tracking_url:null})).toBeNull()
    expect(ndrSemanticCells(item)).toContain('COD')
    expect(ndrSemanticCells(item)).toContain('Out for delivery')
    expect(headings).toContain('Payment Type')
    expect(headings).toContain('Tracking Status')
  })
  it('opens verified courier links or the internal NDR tracking view for live response shapes', () => {
    const caseFor=(provider:string,awb:string,tracking_url:string|null)=>({id:`case-${awb}`,provider,awb,tracking_url,provider_tracking_url:null,products:[]} as unknown as NDRCase)
    expect(ndrTrackingHref(caseFor('shadowfax','SF40928255890','https://tracking.shadowfax.in/SF40928255890'))).toBe('https://tracking.shadowfax.in/SF40928255890')
    expect(ndrTrackingHref(caseFor('shadowfax','SF40928256593',null))).toBe('https://tracker.shadowfax.in/#/awb/SF40928256593/')
    expect(ndrTrackingHref(caseFor('other','A1',null))).toBe('/?ndr_case=case-A1')
    expect(ndrTrackingHref(caseFor('shiprocket','SRCS1904596435','https://shiprocket.co/tracking/SRCS1904596435'))).toBe('https://shiprocket.co/tracking/SRCS1904596435')
    expect(ndrTrackingHref(caseFor('delhivery','1234567890','https://www.delhivery.com/track/package/1234567890'))).toBe('https://www.delhivery.com/track-v2/package/1234567890')
    expect(ndrTrackingUrl(caseFor('shiprocket','SRCS1904596435','javascript:alert(1)'))).toBe('https://mumchies-foods.shiprocket.co/tracking/SRCS1904596435')
    expect(ndrTrackingUrl(caseFor('other','A1','javascript:alert(1)'))).toBeNull()
  })
  it('renders each supplied AWB as a new-tab tracking link', () => {
    const cases=[
      {id:'case-sf-1',awb:'SF40928255890',provider:'shadowfax',tracking_url:null,provider_tracking_url:null,products:[]},
      {id:'case-sf-2',awb:'SF40928256593',provider:'shadowfax',tracking_url:'https://tracking.shadowfax.in/SF40928256593',provider_tracking_url:null,products:[]},
      {id:'case-sr',awb:'SRCS1904596435',provider:'shiprocket',tracking_url:'https://shiprocket.co/tracking/SRCS1904596435',provider_tracking_url:null,products:[]},
    ] as unknown as NDRCase[]
    const html=renderToStaticMarkup(<NDRTable cases={cases} loading={false} open={async()=>{}} copyOrder={async()=>{}} />)
    expect(html).toContain('href="https://tracker.shadowfax.in/#/awb/SF40928255890/"')
    expect(html).toContain('href="https://tracking.shadowfax.in/SF40928256593"')
    expect(html).toContain('href="https://shiprocket.co/tracking/SRCS1904596435"')
    expect(html.match(/target="_blank"/g)).toHaveLength(3)
  })
  it('sends grid filters to the backend', async () => {
    const fetchMock = vi.spyOn(globalThis, 'fetch').mockImplementation(async()=>new Response(JSON.stringify({items:[],total:0}), { status: 200, headers: { 'Content-Type': 'application/json' } }))
    await getNDRCases({ courier:'shadowfax', priority:'high', status:'new' })
    const url = new URL(String(fetchMock.mock.calls[0][0])); expect(url.searchParams.get('courier')).toBe('shadowfax'); expect(url.searchParams.get('priority')).toBe('high')
  })
  it('sends every KPI filter to the backend across the full result set', async () => {
    const fetchMock = vi.spyOn(globalThis, 'fetch').mockImplementation(async()=>new Response(JSON.stringify({items:[],total:0}), { status: 200, headers: { 'Content-Type': 'application/json' } }))
    for (const kpi of ['active','new_today','awaiting_customer','courier_pending','resolved_today','over_sla'] as const) await getNDRCases({kpi})
    expect(fetchMock.mock.calls.map(call=>new URL(String(call[0])).searchParams.get('kpi'))).toEqual(['active','new_today','awaiting_customer','courier_pending','resolved_today','over_sla'])
  })
  it('combines KPI, courier and search filters', async () => {
    const fetchMock = vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response(JSON.stringify({items:[],total:0}), { status: 200, headers: { 'Content-Type': 'application/json' } }))
    await getNDRCases({kpi:'over_sla',courier:'delhivery',search:'323500'})
    const query=new URL(String(fetchMock.mock.calls[0][0])).searchParams
    expect(Object.fromEntries(query)).toMatchObject({kpi:'over_sla',courier:'delhivery',search:'323500'})
  })
  it('toggles a selected KPI and gives selected cards highlighted styling', () => {
    expect(toggleKpi(undefined,'active')).toBe('active')
    expect(toggleKpi('active','active')).toBeUndefined()
    expect(toggleKpi('active','over_sla')).toBe('over_sla')
    expect(kpiButtonClass(true)).toContain('border-orange-400')
    expect(kpiButtonClass(false)).not.toContain('border-orange-400')
  })
  it('shows Shopify API source without a stale GDrive warning', () => {
    const result=shopifyPresentation(summary({source:'api'},['GDrive Shopify CSV is 8 days old']))
    expect(result).toMatchObject({matchText:'33/39 matched',sourceLabel:'API',visibleWarnings:[]})
  })
  it('shows GDrive fallback and its stale warning only for that source', () => {
    const result=shopifyPresentation(summary({source:'gdrive_csv'},['GDrive Shopify CSV is 8 days old']))
    expect(result.sourceLabel).toBe('GDrive fallback')
    expect(result.visibleWarnings).toEqual(['GDrive Shopify CSV is 8 days old'])
  })
  it('uses null-safe Shopify fallbacks', () => {
    const result=shopifyPresentation(summary(undefined,undefined,false))
    expect(`${result.matchText} ${result.sourceLabel} ${result.visibleWarnings.join(' ')}`).not.toMatch(/undefined|\[object Object\]/)
    expect(result.matchText).toBe('Unavailable')
  })
})

function summary(shopify?:Record<string,unknown>, warnings?:string[], includeCounts=true):NDRSummary {
  return {
    active_ndr:1,new_today:1,awaiting_customer:0,courier_pending:0,resolved_today:0,over_sla:0,last_sync_at:null,last_sync_status:'completed',
    source_counts:includeCounts?{phones_matched:33,phones_total:39}:null,
    source_health:shopify||warnings?{shopify:{status:'success',phones_matched:33,phones_total:39,...shopify},...(warnings?{warnings}:{})}:null,
  }
}
