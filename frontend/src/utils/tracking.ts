// Prefer the provider's customer-facing URL (including signed short links).
export function trackingLink(provider?: string | null, number?: string | null, ...links: (string | null | undefined)[]) {
  const awb = number?.trim()
  if (!awb) return undefined
  for (const link of links) {
    if (!link) continue
    try {
      const url = new URL(link)
      if (url.protocol === 'https:' && !url.username && !url.password && !url.pathname.startsWith('/api/v1/')) return url.href
    } catch { /* Try the next source. */ }
  }
  const id = encodeURIComponent(awb)
  switch (provider?.trim().toLowerCase()) {
    case 'shadowfax':
    case 'shadowfax direct': return 'https://track.shadowfax.in/track?order=new&trackingId=' + id
    case 'delhivery':
    case 'delhivery direct': return 'https://www.delhivery.com/track/package/' + id
    case 'shiprocket': return 'https://mumchies-foods.shiprocket.co/tracking/' + id
    default: return undefined
  }
}
