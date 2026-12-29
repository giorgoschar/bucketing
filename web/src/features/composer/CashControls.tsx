import { type Dispatch, useEffect } from 'react'
import { Segmented } from './bridge'
import { formatCents } from './currencies'
import { useCashBalances } from './hooks/useComposerData'
import type { Action, ComposerState, TookFrom } from './state'

const OPTIONS = [
  { value: 'none', label: 'My wallet' },
  { value: 'stash', label: 'My stash' },
] as const

export interface CashControlsProps {
  s: ComposerState
  dispatch: Dispatch<Action>
  householdCurrency: string
  meId: string
  onStash: (cents: number | null) => void
}

/** Method Cash: paid from the wallet (default) or straight from the stash, with what is in it now. */
export function CashControls({ s, dispatch, meId, householdCurrency, onStash }: CashControlsProps) {
  const { stash, wallet } = useCashBalances()
  const fromStash = s.tookFrom === 'stash'
  useEffect(() => {
    onStash(fromStash ? stash : null)
    return () => onStash(null)
  }, [fromStash, stash, onStash])
  // The wallet shown is yours: nothing to say when someone else pays from theirs.
  const shown = fromStash ? stash : s.paidBy === meId ? wallet : null
  return (
    <div className="composer__cash">
      <Segmented<TookFrom> label="Paid from" options={OPTIONS} value={s.tookFrom}
        onChange={(value) => dispatch({ type: 'setTookFrom', value, meId })} />
      {shown !== null && (
        <p className="composer__wallet">{`${fromStash ? 'Stash' : 'Wallet'}: ${formatCents(shown, householdCurrency)}`}</p>
      )}
    </div>
  )
}
