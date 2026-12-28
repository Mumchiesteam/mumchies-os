/** Normalize only recognizable Indian mobile numbers; never dial a malformed value. */
export function customerTelUrl(value: string | null | undefined): string | null {
  const raw = String(value ?? '').trim()
  if (!/^\+?[0-9\s().-]+$/.test(raw)) return null
  let digits = raw.replace(/\D/g, '')
  if (raw.startsWith('+')) {
    if (!/^91[6-9]\d{9}$/.test(digits)) return null
  } else if (/^0091[6-9]\d{9}$/.test(digits)) {
    digits = digits.slice(2)
  } else if (/^0[6-9]\d{9}$/.test(digits)) {
    digits = '91' + digits.slice(1)
  } else if (/^[6-9]\d{9}$/.test(digits)) {
    digits = '91' + digits
  }
  return /^91[6-9]\d{9}$/.test(digits) ? `tel:+${digits}` : null
}
