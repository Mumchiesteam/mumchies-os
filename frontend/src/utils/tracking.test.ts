import { it, expect } from 'vitest'
import { trackingLink } from './tracking'
it('uses the customer link or the correct courier AWB', () => {
  expect(trackingLink('shadowfax', 'ABC', 'https://exp.shadowfax.in/token')).toBe('https://exp.shadowfax.in/token')
  expect(trackingLink('Shadowfax Direct', 'SF#1', 'javascript:alert(1)')).toContain('/#/awb/SF%231/')
  expect(trackingLink('delhivery', '12', 'https://os.invalid/api/v1/tracking')).toBe('https://www.delhivery.com/track-v2/package/12')
  expect(trackingLink('Shiprocket', ' 123 ')).toBe('https://mumchies-foods.shiprocket.co/tracking/123')
  expect(trackingLink('delhivery', '123', 'https://www.delhivery.com/track/package/123')).toBe('https://www.delhivery.com/track-v2/package/123')
  expect(trackingLink('unknown', '123')).toBeUndefined()
  expect(trackingLink('shadowfax', ' ')).toBeUndefined()
})
