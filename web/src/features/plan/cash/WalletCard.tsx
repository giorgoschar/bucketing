import { CENT_EPS, euros, initial, tint } from './format'
import { type CashWalletMemberOut, num } from './types'

export interface WalletCardProps {
  member: CashWalletMemberOut
  index: number
  currency: string
  canWrite: boolean
  /** A recount is dated today, so it shows only on this month's card (review I5). */
  current: boolean
  onRecount: () => void
}

/** One member's wallet: what they took and spent in the month and, on your own card, what is in it now. */
export function WalletCard({ member, index, currency, canWrite, current, onRecount }: WalletCardProps) {
  const w = member.wallet
  const own = member.is_me
  const e = (v: number) => euros(v, currency)
  const short = w.balance !== null && w.balance < -CENT_EPS
  return (
    <article className="ui-card cash-wallet" aria-label={`${member.name}'s wallet`}>
      <div className="cash-wallet__head">
        <span className="cash-avatar" style={{ ['--tint' as string]: tint(index) }} aria-hidden="true">{initial(member.name)}</span>
        <span className="cash-wallet__name">{member.name}{own && <span className="cash-wallet__you"> (you)</span>}</span>
        {w.balance !== null && (
          <span className="cash-wallet__now">
            <span className={short ? 'ui-num cash-wallet__balance ui-neg' : 'ui-num cash-wallet__balance'}>{e(w.balance)}</span>
            <span className="cash-wallet__caption">in your wallet now</span>
          </span>
        )}
      </div>
      {short && <p className="cash-wallet__short" role="note">You logged more cash than you took. Recount to set it right.</p>}
      <dl className="cash-eq">
        <Cell k="Took" v={e(num(w.taken))} />
        {num(w.put_back) > CENT_EPS && <Cell k="Put back" v={e(num(w.put_back))} />}
        <Cell k="Spent" v={e(num(w.logged) + num(w.outs))} />
      </dl>
      {own && current && (
        <div className="cash-wallet__foot">
          <button type="button" className="btn btn--sm" disabled={!canWrite} onClick={onRecount}>Recount wallet</button>
          {!canWrite && <span className="cash-offline-hint">Connect to change cash</span>}
        </div>
      )}
    </article>
  )
}

function Cell({ k, v }: { k: string; v: string }) {
  return (
    <div className="cash-eq__cell">
      <dt className="cash-eq__k">{k}</dt>
      <dd className="cash-eq__v ui-num">{v}</dd>
    </div>
  )
}
