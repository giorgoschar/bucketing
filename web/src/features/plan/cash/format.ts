import { formatMoney } from '../../../ui/format'
import { parseCents } from '../../composer/amount'

/** A cash write's idempotency key (C5): a uuid4. */
export const newClientId = (): string => crypto.randomUUID()

/** Below half a cent counts as zero (spec §4.2, §4.6). */
export const CENT_EPS = 0.005

export const euros = (v: number, currency = 'EUR', signed = false) => formatMoney(v, { currency, signed })

/** Who a member is on screen: their initial, tinted by their place in the list. */
export const initial = (name: string) => (name.trim()[0] ?? '?').toUpperCase()
export const tint = (i: number) => `var(--c${(i % 6) + 1})`

/** Typed money ("12,5" or "12.50") in cents, or null when blank or malformed (composer parsing). */
export function typedCents(v: string): number | null {
  return v.trim() === '' ? null : parseCents(v.replace(/[\s€]/g, ''))
}
