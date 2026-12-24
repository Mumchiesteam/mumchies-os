import { describe, expect, it } from 'vitest'
import { combine, stats, groups } from './courierPerformance'
const batch = {
  id: 1,
  filename: 'test.csv',
  source: 'Shiprocket',
  author: 'ops',
  count: 1,
  active: true,
  uploaded: '2026-12-25',
}
const os = {
  awb: '0001',
  osid: '10',
  order: '1',
  source: 'Shiprocket',
  partner: 'X',
  status: 'Booked',
  booked: '2026-12-01',
  quote: 100,
}
describe('courier reports', () => {
  it('merges repeated snapshots, preserves history, separates replacements and carriers', () => {
    const list = combine(
      [os],
      [batch],
      [
        {
          id: 1,
          batch: 1,
          fields: {
            awb: '0001',
            status: 'Delivered',
            pickup: '2026-12-02',
            delivered: '2026-12-04',
            due: '2026-12-04',
            cod: 400,
            paid: 399.75,
            charge: 56,
          },
        },
        { id: 2, batch: 1, fields: { awb: '0001', status: 'NDR', asof: '2026-12-03' } },
        {
          id: 3,
          batch: 1,
          fields: { awb: '0002', order: '1', partner: 'Y', status: 'RTO delivered', due: '2026-12-04', cod: 400 },
        },
        { id: 4, batch: 1, fields: { awb: '0003', status: 'Delivered', payment: 'partial_cod', cod: 400 } },
        { id: 5, batch: 1, fields: { awb: '0004', status: 'Cancelled' } },
      ],
    )
    expect(stats(list)).toMatchObject({
      total: 4,
      delivered: 2,
      returns: 1,
      closed: 3,
      eligible: 3,
      ndr: 1,
      ontime: 1,
      due: 1,
      avg: 2,
      charges: 1,
      cost: 56,
      short: 0.25,
      cod: 2,
      review: 2,
    })
    expect(groups(list, true)).toHaveLength(3)
    expect(groups(list, false)).toHaveLength(1)
  })
  it('distinguishes a suspected missing scan from an explicit failure and unknown cost', () => {
    const data = combine(
      [
        { ...os, booked: '2020-01-01' },
        { ...os, source: 'Shadowfax', status: 'Pickup failed' },
      ],
      [{ ...batch, active: false }],
      [{ id: 1, batch: 1, fields: { awb: '0001', status: 'Delivered' } }],
    )
    expect(stats(data)).toMatchObject({ total: 2, missing: 2, scans: 1, delivered: 0, cost: null, short: null })
  })
})
