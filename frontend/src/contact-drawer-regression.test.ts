import { afterEach, describe, expect, it, vi } from 'vitest'
import source from './App.tsx?raw'
import { mergeContactActivity } from './order-drawer-integrity'
import { saveAndVerifyOrderAddress, type OrderOperations } from './services/orders'

const canonical = {
  address_draft_token: 'signed-for-current-order-and-revision',
  address_revision: 4,
  address_verified: true,
  corrected_address: { customer_name: 'Test Customer', pincode: '560001' },
  verified_address_snapshot: { customer_name: 'Test Customer', pincode: '560001' },
  address_sync_results: { status: 'success', revision: 4 },
  shipment: { awb: 'existing-test-awb' },
  selected_courier: { courier_id: 'test-courier' },
  booking_eligibility: { eligible: true, shipment_exists: true },
  call_logs: [],
  address_confirmation_comments: [],
  human_actions: [],
  timeline_events: [],
} as unknown as OrderOperations

const contactResponse = {
  // The contact API's local projection deliberately omits the signed token.
  address_revision: 0,
  address_verified: false,
  corrected_address: null,
  verified_address_snapshot: null,
  shipment: null,
  selected_courier: null,
  call_logs: [{ result: 'Confirmed', timestamp: '2026-12-19T05:58:59Z', operator: 'Test', comment: null }],
  address_confirmation_comments: [{ comment: 'Confirmed', timestamp: '2026-12-19T05:58:59Z', operator: 'Test' }],
  human_actions: [],
  timeline_events: [],
}

afterEach(() => vi.unstubAllGlobals())

describe('contact saves preserve the loaded order drawer', () => {
  it('updates the COD outcome without overwriting the current signed address or shipment', () => {
    const result = mergeContactActivity(canonical, contactResponse, 'call')
    expect(result).toEqual({ ...canonical, call_logs: contactResponse.call_logs })
    expect(result?.address_draft_token).toBe(canonical.address_draft_token)
    expect(result?.address_revision).toBe(4)
  })

  it('can immediately send the same signed revision to Save & Verify after COD confirmation', async () => {
    const current = mergeContactActivity(canonical, contactResponse, 'call')!
    const fetch = vi.fn().mockResolvedValue(new Response(JSON.stringify({ operations: canonical, verified: true }), { status: 200 }))
    vi.stubGlobal('fetch', fetch)
    await expect(saveAndVerifyOrderAddress('test-order', {
      draft_order_id: 'test-order', draft_generation: 1,
      expected_revision: current.address_revision, draft_token: current.address_draft_token,
    })).resolves.toMatchObject({ verified: true })
    expect(JSON.parse(fetch.mock.calls[0][1].body)).toMatchObject({
      draft_order_id: 'test-order', expected_revision: 4, draft_token: canonical.address_draft_token,
    })
  })

  it('preserves the current signed revision on a prepaid address confirmation comment as well', () => {
    expect(mergeContactActivity(canonical, contactResponse, 'comment')).toEqual({
      ...canonical, address_confirmation_comments: contactResponse.address_confirmation_comments,
    })
  })

  it('does not initialize an empty drawer from a contact result', () => {
    expect(mergeContactActivity(null, contactResponse, 'call')).toBeNull()
  })

  it('keeps the active drawer identity and avoids full reinitialization on contact saves', () => {
    const call = source.slice(source.indexOf('const saveCallLog'), source.indexOf('const saveAddressConfirmation'))
    const comment = source.slice(source.indexOf('const saveAddressConfirmation'), source.indexOf('const refreshAddressBookingEligibility'))
    expect(call).toContain("setOperations(current => mergeContactActivity(current, updated, 'call'))")
    expect(comment).toContain("setOperations(current => mergeContactActivity(current, updated, 'comment'))")
    for (const flow of [call, comment]) {
      expect(flow).toContain('generation !== drawerGenerationRef.current || selectedOrderId !== orderId')
      expect(flow).not.toContain('setOperations(updated)')
      expect(flow).not.toContain('openOrder(')
      expect(flow).not.toContain('setAddressDraft(')
    }
  })
})
