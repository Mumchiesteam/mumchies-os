import type { OrderOperations } from './services/orders'

export type DrawerIdentity = { orderId: string; generation: number }
export type DrawerQuoteIdentity = DrawerIdentity & { contextKey: string | null }
export type CourierSessionIdentity = DrawerQuoteIdentity & { requestId: number }

export const emptyAddressDraft = () => ({ customer_name: '', phone: '', address_line1: '', address_line2: '', landmark: '', city: '', state: '', pincode: '' })

export function isCurrentDrawerRequest(request: DrawerIdentity, currentOrderId: string | null, currentGeneration: number): boolean {
  return request.orderId === currentOrderId && request.generation === currentGeneration
}

export function isCurrentDrawerQuote(quote: DrawerQuoteIdentity | null, current: DrawerQuoteIdentity | null): boolean {
  return quote !== null && current !== null && quote.contextKey !== null && current.contextKey !== null && quote.orderId === current.orderId && quote.generation === current.generation && quote.contextKey === current.contextKey
}

export function isCurrentCourierSession(session: CourierSessionIdentity | null, current: CourierSessionIdentity | null): boolean {
  return session !== null && current !== null
    && session.orderId === current.orderId
    && session.generation === current.generation
    && session.contextKey !== null
    && current.contextKey !== null
    && session.contextKey === current.contextKey
    && session.requestId === current.requestId
}

export function canUseDraft(draft: DrawerIdentity | null, currentOrderId: string | null, currentGeneration: number, initializing: boolean): boolean {
  return !initializing && draft !== null && isCurrentDrawerRequest(draft, currentOrderId, currentGeneration)
}


// Contact mutations return the local activity projection, not the enriched
// operations read (which owns the signed address revision and shipment facts).
// Never replace that authoritative snapshot with a contact-only response.
export function mergeContactActivity(
  current: OrderOperations | null,
  update: Pick<OrderOperations, 'call_logs' | 'address_confirmation_comments' | 'human_actions' | 'timeline_events'>,
  kind: 'call' | 'comment',
): OrderOperations | null {
  if (!current) return null
  return {
    ...current,
    ...(kind === 'call' ? { call_logs: update.call_logs } : { address_confirmation_comments: update.address_confirmation_comments }),
    human_actions: update.human_actions ?? current.human_actions,
    timeline_events: update.timeline_events ?? current.timeline_events,
  }
}
