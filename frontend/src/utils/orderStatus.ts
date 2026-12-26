import type { Order } from '../services/orders'

export type OperationalStatus = 'Call Pending' | 'Callback Required' | 'On Hold' | 'Address Verification Pending' | 'Ready for Booking' | 'Booked' | 'Shipped' | 'NDR' | 'Delivered' | 'Cancelled' | 'Needs Review' | 'Customer Requested Cancellation'

export const isCancelled = (order: Order) => Boolean(order.cancelledAt || order.shopifyStatus === 'cancelled' || (order.payment === 'COD' && order.tags.join(' ').toLowerCase().includes('cancel')))
const isShipped = (order: Order) => {
  const ful = (order.fulfillmentStatus || '').toLowerCase()
  const shopifySt = (order.shopifyStatus || '').toLowerCase()
  const trackingSt = (order.externalTracking?.status || '').toLowerCase()
  const tagsStr = order.tags.join(' ').toLowerCase()
  if (ful === 'unfulfilled') {
    const shippedKeywords = ['shipped', 'picked up', 'dispatched', 'in transit', 'out for delivery']
    return shippedKeywords.some(k => trackingSt.includes(k) || tagsStr.includes(k)) || Boolean(order.externalTracking?.awb)
  }
  const isFulfilled = ful === 'fulfilled' || ful === 'shipped' || ful === 'partially_fulfilled' || shopifySt === 'fulfilled' || shopifySt === 'shipped'
  const shippedKeywords = ['shipped', 'picked up', 'dispatched', 'in transit', 'out for delivery']
  const isTrackingShipped = shippedKeywords.some(k => trackingSt.includes(k) || tagsStr.includes(k))
  return isFulfilled || isTrackingShipped || Boolean(order.externalTracking?.awb)
}
const shipmentStates = (order: Order) => [order.fulfillmentStatus, order.shopifyStatus, ...order.tags, order.externalTracking?.status, order.shipment?.latest_status]
  .map(value => (value || '').toLowerCase().replace(/[_-]/g, ' '))
const isDelivered = (order: Order) => shipmentStates(order).some(value => /\bdelivered\b/.test(value) && !/\b(not|rto|return|returned)\b/.test(value))
const isNdr = (order: Order) => shipmentStates(order).some(value => /\b(ndr|undelivered|not delivered|delivery failed|delivery attempt failed)\b/.test(value))
export const isBooked = (order: Order) => {
  const shipment = order.shipment
  if (!shipment) return false
  const text = (value: unknown) => String(value ?? '').trim().toLowerCase()
  const unassignedShiprocket = text(shipment.provider) === 'shiprocket'
    && text(shipment.booking_status) === 'pending_awb' && text(shipment.latest_status) === 'new'
    && Boolean(text(shipment.shiprocket_order_id) && text(shipment.shipment_id))
    && ['', 'new', 'created'].includes(text(shipment.normalized_status))
    && ![shipment.awb, shipment.shopify_tracking_number, shipment.shopify_fulfillment_id,
      shipment.booked_at, shipment.courier_id, shipment.courier_name, shipment.courier_service,
      shipment.tracking_url, shipment.label_url, shipment.manifested_at, shipment.dispatch_status,
      shipment.latest_tracking_at, shipment.terminal_status, shipment.delivered_at,
      shipment.booking_confidence, shipment.reconciliation_status].some(value => Boolean(text(value)))
  if (unassignedShiprocket) return false
  if (shipment.awb || shipment.shopify_tracking_number || shipment.shipment_id) return true
  return Boolean(shipment.provider_order_id && ['booked', 'complete', 'completed', 'awb_assigned'].includes(String(shipment.booking_status || '').toLowerCase()))
}

export const hasShipmentEvidence = (order: Order) => isBooked(order) || Boolean(order.externalTracking?.awb)

export const listStatus = (order: Order): OperationalStatus => {
  if (order.operationalStatus) return order.operationalStatus as OperationalStatus
  if (isCancelled(order)) return 'Cancelled'
  if (isDelivered(order)) return 'Delivered'
  if (isNdr(order)) return 'NDR'
  if (isShipped(order)) return 'Shipped'
  if (isBooked(order)) return 'Booked'
  return order.payment === 'Prepaid'
    ? order.addressVerified ? 'Ready for Booking' : 'Address Verification Pending'
    : order.latestCallResult === 'Callback Requested' ? 'Callback Required'
      : order.latestCallResult === 'Confirmed' ? order.addressVerified ? 'Ready for Booking' : 'Address Verification Pending'
        : order.latestCallResult === 'Wrong Number' ? 'Needs Review'
          : 'Call Pending'
}
