import { fireEvent, screen, waitFor, within } from '@testing-library/react'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { type FakeApi, fakeApi, reply } from '../../../test/fakeApi'
import { cashRoutes, cashWallets, readRoutes } from '../../../test/fixtures'
import { renderWithProviders, resetTestEnv } from '../../../test/render'
import { Cash } from './Cash'

beforeEach(() => {
  vi.useFakeTimers({ toFake: ['Date'] })
  vi.setSystemTime(new Date(2026, 9, 7, 12))
})
afterEach(resetTestEnv)

/** Polish P3: the cash client_id (C5). */

const MOVEMENTS = 'POST /api/v1/cash/movements' as const
const posts = (api: FakeApi) => api.callsTo(MOVEMENTS)
const idOf = (api: FakeApi, n: number) => (posts(api)[n].body as { client_id: string }).client_id

async function renderCash(over: Parameters<typeof cashRoutes>[0] = {}) {
  const api = fakeApi({ ...readRoutes(), ...cashRoutes(over) })
  renderWithProviders(<Cash />, { route: '/plan?view=cash' })
  return api
}

// ---- C5: one client_id per write

it('a take that fails is retried with the same client_id; the next take gets a new one', async () => {
  const api = await renderCash()
  api.on(MOVEMENTS, () => reply(502))
  const stash = await screen.findByRole('region', { name: 'My stash' })
  fireEvent.click(within(stash).getByRole('button', { name: 'Take' }))
  const sheet = await screen.findByRole('dialog', { name: 'Take cash' })
  fireEvent.change(within(sheet).getByLabelText('Amount'), { target: { value: '40' } })
  fireEvent.click(within(sheet).getByRole('button', { name: 'Take €40.00' }))
  await waitFor(() => expect(posts(api)).toHaveLength(1))
  // The sheet stays open on the failure: the retry is the same write.
  await waitFor(() => expect(within(sheet).getByRole('button', { name: 'Take €40.00' })).toBeEnabled())
  api.on(MOVEMENTS, () => Response.json({ id: 'm-new' }, { status: 201 }))
  fireEvent.click(within(sheet).getByRole('button', { name: 'Take €40.00' }))
  await waitFor(() => expect(posts(api)).toHaveLength(2))
  expect(idOf(api, 1)).toBe(idOf(api, 0))
  await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())

  fireEvent.click(within(await screen.findByRole('region', { name: 'My stash' })).getByRole('button', { name: 'Take' }))
  const again = await screen.findByRole('dialog', { name: 'Take cash' })
  fireEvent.change(within(again).getByLabelText('Amount'), { target: { value: '40' } })
  fireEvent.click(within(again).getByRole('button', { name: 'Take €40.00' }))
  await waitFor(() => expect(posts(api)).toHaveLength(3))
  expect(idOf(api, 2)).not.toBe(idOf(api, 0))
})

it('a count that fails is retried with the same client_id', async () => {
  const api = await renderCash({ wallets: cashWallets({ stash: -20 }) })
  api.on(MOVEMENTS, () => reply(503))
  fireEvent.click(await screen.findByRole('button', { name: 'Count now' }))
  const sheet = await screen.findByRole('dialog', { name: 'Count your stash' })
  fireEvent.change(within(sheet).getByLabelText('Counted'), { target: { value: '0' } })
  fireEvent.click(within(sheet).getByRole('button', { name: 'Save count' }))
  await waitFor(() => expect(posts(api)).toHaveLength(1))
  await waitFor(() => expect(within(sheet).getByRole('button', { name: 'Save count' })).toBeEnabled())
  fireEvent.click(within(sheet).getByRole('button', { name: 'Save count' }))
  await waitFor(() => expect(posts(api)).toHaveLength(2))
  expect(idOf(api, 1)).toBe(idOf(api, 0))
})

// Fix round 1 (review I-1): the server answers a known id with the earlier movement whatever the body, so
// the id holds only while the write is the same one.
async function failedTake() {
  const api = await renderCash()
  api.on(MOVEMENTS, () => reply(502))
  const stash = await screen.findByRole('region', { name: 'My stash' })
  fireEvent.click(within(stash).getByRole('button', { name: 'Take' }))
  const sheet = await screen.findByRole('dialog', { name: 'Take cash' })
  fireEvent.change(within(sheet).getByLabelText('Amount'), { target: { value: '40' } })
  fireEvent.click(within(sheet).getByRole('button', { name: 'Take €40.00' }))
  await waitFor(() => expect(posts(api)).toHaveLength(1))
  await waitFor(() => expect(within(sheet).getByRole('button', { name: 'Take €40.00' })).toBeEnabled())
  return { api, sheet }
}

it('after a failed take, a changed amount is a new write: a new client_id', async () => {
  const { api, sheet } = await failedTake()
  fireEvent.change(within(sheet).getByLabelText('Amount'), { target: { value: '50' } })
  fireEvent.click(within(sheet).getByRole('button', { name: 'Take €50.00' }))
  await waitFor(() => expect(posts(api)).toHaveLength(2))
  expect(idOf(api, 1)).not.toBe(idOf(api, 0))
  // Changed again (even back to the first amount): not the body last sent, so another new id.
  await waitFor(() => expect(within(sheet).getByRole('button', { name: 'Take €50.00' })).toBeEnabled())
  fireEvent.change(within(sheet).getByLabelText('Amount'), { target: { value: '40' } })
  fireEvent.click(within(sheet).getByRole('button', { name: 'Take €40.00' }))
  await waitFor(() => expect(posts(api)).toHaveLength(3))
  expect(idOf(api, 2)).not.toBe(idOf(api, 1))
  expect(idOf(api, 2)).not.toBe(idOf(api, 0))
})

it.each<[string, (sheet: HTMLElement) => void]>([
  ['the mode', (sheet) => fireEvent.click(within(within(sheet).getByRole('group', { name: 'Cash action' })).getByRole('button', { name: 'Put back' }))],
  ['the note', (sheet) => fireEvent.change(within(sheet).getByLabelText('Note (optional)'), { target: { value: 'Laiki' } })],
  ['the date', (sheet) => fireEvent.change(within(sheet).getByLabelText('Date'), { target: { value: '2026-10-05' } })],
  ['the source', (sheet) => fireEvent.click(within(sheet).getByRole('radio', { name: /Bank or ATM/ }))],
  ['the spend toggle', (sheet) => fireEvent.click(within(sheet).getByRole('switch', { name: /I spent it on/ }))],
])('after a failed take, changing %s mints a new client_id', async (_what, change) => {
  const { api, sheet } = await failedTake()
  change(sheet)
  fireEvent.click(within(sheet).getByRole('button', { name: /€40\.00/ }))
  await waitFor(() => expect(posts(api)).toHaveLength(2))
  expect(idOf(api, 1)).not.toBe(idOf(api, 0))
})

it('after a failed count, a different count is a new client_id', async () => {
  const api = await renderCash({ wallets: cashWallets({ stash: -20 }) })
  api.on(MOVEMENTS, () => reply(503))
  fireEvent.click(await screen.findByRole('button', { name: 'Count now' }))
  const sheet = await screen.findByRole('dialog', { name: 'Count your stash' })
  fireEvent.change(within(sheet).getByLabelText('Counted'), { target: { value: '0' } })
  fireEvent.click(within(sheet).getByRole('button', { name: 'Save count' }))
  await waitFor(() => expect(posts(api)).toHaveLength(1))
  await waitFor(() => expect(within(sheet).getByRole('button', { name: 'Save count' })).toBeEnabled())
  fireEvent.change(within(sheet).getByLabelText('Counted'), { target: { value: '5' } })
  fireEvent.click(within(sheet).getByRole('button', { name: 'Save count' }))
  await waitFor(() => expect(posts(api)).toHaveLength(2))
  expect(idOf(api, 1)).not.toBe(idOf(api, 0))
})
