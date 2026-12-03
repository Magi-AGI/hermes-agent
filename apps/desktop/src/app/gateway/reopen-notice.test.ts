import { describe, expect, it, vi } from 'vitest'

import { en } from '@/i18n/en'

import { haltedReopenMessage, pendingReopenNotice, retrySessionReopen } from './reopen-notice'

const copy = en.boot.errors

describe('pendingReopenNotice (S3: reopen left unfinished by a previous run)', () => {
  it('offers a retry for pending windows and never starts it by itself', () => {
    const retry = vi.fn()
    const notice = pendingReopenNotice({ kind: 'pending', count: 2 }, retry)

    expect(notice).toMatchObject({
      id: 'session-reopen',
      kind: 'warning',
      title: copy.reopenInterruptedTitle,
      message: copy.reopenInterruptedMessage(2),
      action: { label: copy.reopenHaltedRetry }
    })
    expect(retry).not.toHaveBeenCalled()
    notice?.action?.onClick()
    expect(retry).toHaveBeenCalledTimes(1)
  })

  it('explains an unreadable cursor, with no retry and no raw error text', () => {
    const notice = pendingReopenNotice({ kind: 'unreadable' }, vi.fn())

    expect(notice).toMatchObject({ kind: 'warning', message: copy.reopenUnreadableMessage })
    expect(notice?.action).toBeUndefined()
    expect(notice?.detail).toBeUndefined()
  })

  it('explains exhausted retries, with no retry', () => {
    const notice = pendingReopenNotice({ kind: 'exhausted', max: 3 }, vi.fn())

    expect(notice).toMatchObject({ message: copy.reopenExhaustedMessage(3) })
    expect(notice?.action).toBeUndefined()
  })

  it('shows nothing when nothing is pending', () => {
    expect(pendingReopenNotice(null, vi.fn())).toBeNull()
  })
})

describe('retrySessionReopen (the "Retry remaining windows" button)', () => {
  it('stays quiet when the retry runs', async () => {
    const show = vi.fn()

    await retrySessionReopen(async () => ({ ok: true }), show)
    expect(show).not.toHaveBeenCalled()
  })

  it.each([
    [{ ok: false, reason: 'unreadable', error: 'x' }, copy.reopenUnreadableMessage],
    [{ ok: false, reason: 'exhausted', max: 3, error: 'x' }, copy.reopenExhaustedMessage(3)],
    [{ ok: false, reason: 'nothing', error: 'x' }, copy.reopenNothingMessage],
    [{ ok: false, error: 'nothing to resume' }, copy.reopenRetryFailedMessage]
  ] as const)('a refused retry is explained visibly, never dropped: %o', async (result, message) => {
    const show = vi.fn()

    await retrySessionReopen(async () => result, show)
    expect(show).toHaveBeenCalledWith(
      expect.objectContaining({ kind: 'warning', title: copy.reopenRetryFailedTitle, message })
    )
    expect(JSON.stringify(show.mock.calls)).not.toContain('"x"')
  })

  it('a retry that throws is explained visibly too', async () => {
    const show = vi.fn()

    await retrySessionReopen(async () => Promise.reject(new Error('ipc gone')), show)
    expect(show).toHaveBeenCalledWith(expect.objectContaining({ message: copy.reopenRetryFailedMessage }))
  })
})

describe('review fixes: states the first version reported wrongly or not at all', () => {
  it('an unreadable saved layout says so (not that the cursor was unreadable) and offers a retry', () => {
    const retry = vi.fn()
    const notice = pendingReopenNotice({ kind: 'layout-unreadable' }, retry)

    expect(notice).toMatchObject({ message: copy.reopenLayoutUnreadableMessage, action: { label: copy.reopenHaltedRetry } })
    expect(notice?.message).not.toBe(copy.reopenUnreadableMessage)
  })

  it.each([
    [{ ok: false, reason: 'layout-unreadable', error: 'x' }, copy.reopenLayoutUnreadableMessage],
    [{ ok: false, reason: 'persist-failed', error: 'x' }, copy.reopenPersistFailedMessage]
  ] as const)('a refused retry names the real cause: %o', async (result, message) => {
    const show = vi.fn()

    await retrySessionReopen(async () => result, show)
    expect(show).toHaveBeenCalledWith(expect.objectContaining({ message }))
  })

  it('a halt caused by unsaveable progress is not described as a backend that stopped responding', () => {
    expect(haltedReopenMessage({ restoredCount: 1, totalCount: 3, profile: null, reason: 'x', kind: 'persist' })).toBe(
      copy.reopenPersistFailedMessage
    )
    expect(haltedReopenMessage({ restoredCount: 1, totalCount: 3, profile: 'work', reason: 'x' })).toBe(
      copy.reopenHaltedMessage(1, 3, 'work')
    )
  })
})

describe('S3 criterion 2.6: skipped slow windows', () => {
  it('a halt that holds only skipped slow windows says the others opened, not that the backend stopped', () => {
    expect(haltedReopenMessage({ restoredCount: 2, totalCount: 3, profile: null, reason: 'x', kind: 'skipped' })).toBe(
      copy.reopenSkippedMessage(2, 3)
    )
  })
})
