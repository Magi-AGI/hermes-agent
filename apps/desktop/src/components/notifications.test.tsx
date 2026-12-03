import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeAll, beforeEach, describe, expect, it } from 'vitest'

import { I18nProvider } from '@/i18n'
import { $notifications, clearNotifications, notify, notifyError } from '@/store/notifications'
import { $poolLimitsSettingsRequest } from '@/store/pool-limits'
import { deferred } from '@/test/deferred'
import { stubResizeObserver } from '@/test/jsdom'

import { NotificationStack, toastTitleClassName } from './notifications'

const LONG_TITLE = 'This turn is no longer in server history (it may have been compressed away).'
const DETAIL = 'target user message is no longer in session history'

beforeAll(stubResizeObserver)

describe('toast titles', () => {
  beforeEach(() => {
    clearNotifications()
    $poolLimitsSettingsRequest.set(0)
  })

  afterEach(() => {
    cleanup()
    clearNotifications()
    $poolLimitsSettingsRequest.set(0)
  })

  it('drops the one-line clamp so a long error title can wrap', () => {
    const className = toastTitleClassName()

    expect(className).toMatch(/\bline-clamp-none\b/)
    expect(className).not.toMatch(/\bline-clamp-1\b/)
    expect(className).toMatch(/\bwhitespace-normal\b/)
    expect(className).toContain('max-h-[4.5em]')
    expect(className).toMatch(/\boverflow-y-auto\b/)
  })

  it.each(['default', 'bottom-right'] as const)(
    'caps the %s toast stack at one back edge and keeps older notifications reachable',
    async placement => {
      for (let index = 0; index < 7; index++) {
        notify({ id: `notice-${index}`, message: `Notice ${index}`, placement, durationMs: 0 })
      }

      render(<NotificationStack />)
      expect(screen.getAllByRole('status')).toHaveLength(1)
      expect(document.querySelectorAll('[data-slot="card-stack-edge"]')).toHaveLength(1)
      fireEvent.click(screen.getByRole('button', { name: /Show.*6/ }))
      expect(screen.getByText('Notice 0')).toBeTruthy()
      expect(screen.getAllByRole('status')).toHaveLength(7)
      fireEvent.click(screen.getAllByRole('button', { name: /Dismiss/ })[0])
      await waitFor(() => expect(screen.queryByText('Notice 6')).toBeNull())
    }
  )

  it('renders the full title and body instead of truncating them', () => {
    notify({ kind: 'error', title: LONG_TITLE, message: DETAIL })

    render(
      <I18nProvider configClient={null} initialLocale="en">
        <NotificationStack />
      </I18nProvider>
    )

    const title = screen.getByText(LONG_TITLE)

    expect(title.textContent).toBe(LONG_TITLE)
    expect(title.getAttribute('title')).toBe(LONG_TITLE)
    expect(title.className).toMatch(/\bline-clamp-none\b/)
    expect(title.className).not.toMatch(/\bline-clamp-1\b/)
    expect(title.className).toMatch(/\boverflow-y-auto\b/)
    expect(screen.getByText(DETAIL)).toBeTruthy()
  })

  it('makes a local pool-slot timeout actionable without changing ordinary errors', () => {
    notifyError(
      new Error(
        `Error invoking remote method 'hermes:connection': Error: Local backend start for "research" timed out while waiting for a free slot.`
      ),
      'Failed to switch to profile "research"'
    )

    render(
      <I18nProvider configClient={null} initialLocale="en">
        <NotificationStack />
      </I18nProvider>
    )

    expect(screen.getByText(/Too many bots are running at once/)).toBeTruthy()

    fireEvent.click(screen.getByRole('button', { name: 'Open Advanced Settings' }))

    expect($poolLimitsSettingsRequest.get()).toBe(1)
    expect($notifications.get()).toHaveLength(0)

    notifyError(new Error('gateway unavailable'), 'Failed to switch profile')
    expect($notifications.get()[0]?.action).toBeUndefined()
  })

  it('keeps background pool-slot timeouts quiet if they reach the renderer', () => {
    notifyError(
      new Error('Local backend start for "background" timed out while waiting for a free slot. (background)'),
      'Background profile warm-up failed'
    )

    expect($notifications.get()[0]?.action).toBeUndefined()
  })
})

describe('toast retry', () => {
  beforeEach(() => {
    clearNotifications()
  })

  afterEach(() => {
    cleanup()
    clearNotifications()
  })

  // A retry that fails fast shows the failure again under the same id while
  // the dismissed toast is still leaving, as the chat resume's history-reload
  // notice does (S8 G3).
  it('keeps an error toast clickable when its retry fails and re-shows it while it is still leaving', async () => {
    const failure = deferred()
    let retries = 0

    const showFailure = (message: string) =>
      notify({
        id: 'retry-notice',
        kind: 'error',
        title: 'Resume failed',
        message,
        action: {
          label: 'Retry',
          onClick: () => {
            retries += 1
            void failure.promise.then(() => showFailure('Still failing'))
          }
        }
      })

    showFailure('First failure')

    render(
      <I18nProvider configClient={null} initialLocale="en">
        <NotificationStack />
      </I18nProvider>
    )

    const card = screen.getByRole('alert').closest<HTMLElement>('[data-stack-key]')!

    fireEvent.click(screen.getByRole('button', { name: 'Retry' }))

    // The click dismissed the toast, and its card is still leaving.
    expect($notifications.get()).toEqual([])
    expect(card.hasAttribute('inert')).toBe(true)

    await act(async () => {
      failure.resolve()
    })
    await waitFor(() => expect(screen.getByText('Still failing')).toBeTruthy())

    expect(screen.getByRole('alert').closest('[data-stack-key]')).toBe(card)
    expect.soft(card.getAttribute('data-stack-busy')).toBe('false')
    expect.soft(card.hasAttribute('inert')).toBe(false)
    expect.soft((screen.getByRole('button', { name: 'Retry' }) as HTMLButtonElement).disabled).toBe(false)
    expect
      .soft((screen.getByRole('button', { name: 'Dismiss notification' }) as HTMLButtonElement).disabled)
      .toBe(false)

    fireEvent.click(screen.getByRole('button', { name: 'Retry' }))

    expect(retries).toBe(2)

    // That retry fails at once too (the deferred has settled), so its re-notify
    // lands inside act.
    await act(() => failure.promise)
  })

  it('lets a re-shown toast be dismissed for good', async () => {
    const failure = deferred()

    const showFailure = (message: string) =>
      notify({
        id: 'retry-notice',
        kind: 'error',
        title: 'Resume failed',
        message,
        action: { label: 'Retry', onClick: () => void failure.promise.then(() => showFailure('Still failing')) }
      })

    showFailure('First failure')

    render(
      <I18nProvider configClient={null} initialLocale="en">
        <NotificationStack />
      </I18nProvider>
    )

    const card = screen.getByRole('alert').closest<HTMLElement>('[data-stack-key]')!

    fireEvent.click(screen.getByRole('button', { name: 'Retry' }))

    await act(async () => {
      failure.resolve()
    })
    await waitFor(() => expect(screen.getByText('Still failing')).toBeTruthy())

    expect(screen.getByRole('alert').closest('[data-stack-key]')).toBe(card)

    fireEvent.click(screen.getByRole('button', { name: 'Dismiss notification' }))

    expect($notifications.get()).toEqual([])
    expect(card.hasAttribute('inert')).toBe(true)
    await waitFor(() => expect(screen.queryByText('Still failing')).toBeNull())
  })
})
