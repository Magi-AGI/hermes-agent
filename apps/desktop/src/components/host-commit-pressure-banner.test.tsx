/**
 * S5 host commit-pressure awareness (HERMES-HANDOFF-2026-11-23 §S5): the renderer half.
 * The desktop bridge is faked; the shared notification store is the real one.
 */

import { act, cleanup, render } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import type { DesktopHostCommitPressure } from '@/global'
import { translateNow } from '@/i18n'
import { $notifications, clearNotifications, dismissNotification, notify } from '@/store/notifications'
import { $backendRestartRequest } from '@/store/recovery-requests'

import {
  HOST_COMMIT_NOTICE_ID,
  HOST_COMMIT_UNAVAILABLE_NOTICE_ID,
  HostCommitPressureBanner
} from './host-commit-pressure-banner'

const GiB = 1024 ** 3
const LIMIT = 80 * GiB

function reading(percent: number) {
  return { at: 0, committedBytes: Math.round((LIMIT * percent) / 100), limitBytes: LIMIT, percent }
}

function pressure(overrides: Partial<DesktopHostCommitPressure> = {}): DesktopHostCommitPressure {
  return {
    supported: true,
    seq: 1,
    level: 'normal',
    reading: { status: 'ok', ...reading(50) },
    lastOk: reading(50),
    consumers: { status: 'ok', top: [] },
    consecutiveUnavailable: 0,
    unavailableReads: 0,
    ...overrides
  }
}

const CONSUMERS = {
  status: 'ok' as const,
  top: [
    { name: 'firefox', processCount: 14, privateCommitBytes: Math.round(18.2 * GiB) },
    { name: 'python', processCount: 1, privateCommitBytes: 6 * GiB }
  ]
}

function warning(seq: number, percent = 87.3): DesktopHostCommitPressure {
  return pressure({ seq, level: 'warning', reading: { status: 'ok', ...reading(percent) }, lastOk: reading(percent), consumers: CONSUMERS })
}

function restartRecommended(seq: number, percent = 93.4): DesktopHostCommitPressure {
  return pressure({
    seq,
    level: 'restart-recommended',
    reading: { status: 'ok', ...reading(percent) },
    lastOk: reading(percent),
    consumers: CONSUMERS
  })
}

type Listener = (state: DesktopHostCommitPressure) => void

function installBridge(initial: DesktopHostCommitPressure | Promise<DesktopHostCommitPressure>) {
  let listener: Listener | null = null

  const bridge = {
    getHostCommitPressure: vi.fn(() => Promise.resolve(initial)),
    onHostCommitPressure: vi.fn((callback: Listener) => {
      listener = callback

      return () => {
        listener = null
      }
    }),
    restartBackend: vi.fn(async () => ({ ok: true }))
  }

  Object.assign(window, { hermesDesktop: bridge })

  return {
    bridge,
    push: (state: DesktopHostCommitPressure) =>
      act(() => {
        listener?.(state)
      })
  }
}

const flush = () =>
  act(async () => {
    await Promise.resolve()
    await Promise.resolve()
  })

const pressureNotice = () => $notifications.get().find(item => item.id === HOST_COMMIT_NOTICE_ID)
const unavailableNotice = () => $notifications.get().find(item => item.id === HOST_COMMIT_UNAVAILABLE_NOTICE_ID)

const textOf = (notice: { title?: string; message: string; detail?: string } | undefined) =>
  [notice?.title, notice?.message, notice?.detail].filter(Boolean).join(' ')

describe('HostCommitPressureBanner', () => {
  beforeEach(() => {
    clearNotifications()
  })

  afterEach(() => {
    cleanup()
    clearNotifications()
    vi.restoreAllMocks()
    vi.useRealTimers()
    delete (window as unknown as { hermesDesktop?: unknown }).hermesDesktop
  })

  it('stays silent while commit is normal, pending or unsupported, then warns once a reading is above 85%', async () => {
    const { push } = installBridge(pressure({ reading: { status: 'pending' }, lastOk: null, consumers: { status: 'pending' } }))
    render(<HostCommitPressureBanner />)
    await flush()
    expect($notifications.get()).toEqual([])

    push(pressure({ seq: 2 }))
    push(pressure({ seq: 3, supported: false }))
    expect($notifications.get()).toEqual([])

    push(warning(4))
    expect(pressureNotice()).toBeDefined()
  })

  it('above 85% shows a persistent, non-modal warning that names the top private-commit consumers', async () => {
    vi.useFakeTimers()
    installBridge(warning(1))
    render(<HostCommitPressureBanner />)
    await flush()

    const notice = pressureNotice()
    expect(notice?.kind).toBe('warning')
    expect(notice?.placement).toBe('default')
    expect(textOf(notice)).toContain('87.3%')
    expect(textOf(notice)).toContain('firefox')
    expect(textOf(notice)).toContain('python')
    expect(textOf(notice)).toMatch(/private commit/i)

    // Persistent until the pressure clears or the user dismisses it: no auto-dismiss timer.
    act(() => {
      vi.advanceTimersByTime(30 * 60_000)
    })
    expect(pressureNotice()).toBeDefined()
  })

  it('consumer detail unavailable: the banner still warns and says the consumers are unavailable', async () => {
    installBridge(pressure({ ...warning(1), consumers: { status: 'unavailable', reason: 'Get-Process: Access is denied' } }))
    render(<HostCommitPressureBanner />)
    await flush()

    const text = textOf(pressureNotice())
    expect(text).toContain('87.3%')
    expect(text).toContain('Get-Process: Access is denied')
    expect(text).toMatch(/unavailable/i)
  })

  it('the sustained >90% recommendation names the existing Restart backend command and runs nothing', async () => {
    const windowOpen = vi.spyOn(window, 'open').mockImplementation(() => null)
    const restartRequestsBefore = $backendRestartRequest.get()
    const { bridge } = installBridge(restartRecommended(1))
    render(<HostCommitPressureBanner />)
    await flush()

    const notice = pressureNotice()
    expect(textOf(notice)).toContain('93.4%')
    expect(textOf(notice)).toContain(translateNow('settings.model.restartBackend'))
    expect(notice?.action).toBeUndefined()
    expect(notice?.secondaryAction).toBeUndefined()
    expect(bridge.restartBackend).not.toHaveBeenCalled()
    expect($backendRestartRequest.get()).toBe(restartRequestsBefore)
    expect(windowOpen).not.toHaveBeenCalled()
  })

  it('an unavailable reading during pressure says so, keeps the last real reading labelled, and never shows 0%', async () => {
    installBridge(
      pressure({
        level: 'warning',
        reading: { status: 'unavailable', at: 0, reason: 'powershell.exe timed out after 20000 ms' },
        lastOk: reading(91.2),
        consumers: { status: 'unavailable', reason: 'powershell.exe timed out after 20000 ms' },
        consecutiveUnavailable: 1,
        unavailableReads: 1
      })
    )
    render(<HostCommitPressureBanner />)
    await flush()

    const text = textOf(pressureNotice())
    expect(text).toContain('timed out')
    expect(text).toContain('91.2%')
    expect(text).not.toMatch(/(^|[^\d.])0(\.0)?%/)
  })

  it('recovery clears the banner', async () => {
    const { push } = installBridge(warning(1))
    render(<HostCommitPressureBanner />)
    await flush()
    expect(pressureNotice()).toBeDefined()

    push(pressure({ seq: 2 }))
    expect(pressureNotice()).toBeUndefined()
  })

  it('a dismissed warning stays dismissed until it escalates, and a new episode warns again', async () => {
    const { push } = installBridge(warning(1))
    render(<HostCommitPressureBanner />)
    await flush()

    act(() => dismissNotification(HOST_COMMIT_NOTICE_ID))
    push(warning(2, 88.1))
    expect(pressureNotice()).toBeUndefined()

    push(restartRecommended(3))
    expect(pressureNotice()).toBeDefined()

    push(pressure({ seq: 4 }))
    expect(pressureNotice()).toBeUndefined()

    push(warning(5))
    expect(pressureNotice()).toBeDefined()
  })

  it('routine updates never jump the banner in front of newer notifications; a level change does', async () => {
    const { push } = installBridge(warning(1))
    render(<HostCommitPressureBanner />)
    await flush()
    expect($notifications.get()[0]?.id).toBe(HOST_COMMIT_NOTICE_ID)

    act(() => {
      notify({ id: 'send-failed', kind: 'error', message: 'Send failed' })
    })
    push(warning(2, 88.1))
    expect($notifications.get().map(item => item.id)).toEqual(['send-failed', HOST_COMMIT_NOTICE_ID])

    // Escalating to a restart recommendation is news: it comes to the front, with the new reading.
    push(restartRecommended(3))
    expect($notifications.get()[0]?.id).toBe(HOST_COMMIT_NOTICE_ID)
    expect(textOf(pressureNotice())).toContain('93.4%')

    // In front, a routine update refreshes the reading in place.
    push(restartRecommended(4, 94.6))
    expect($notifications.get().map(item => item.id)).toEqual([HOST_COMMIT_NOTICE_ID, 'send-failed'])
    expect(textOf(pressureNotice())).toContain('94.6%')
  })

  it('characterization: a dismissed restart recommendation stays hidden through a step-down, and shows again on re-escalation', async () => {
    const { push } = installBridge(restartRecommended(1))
    render(<HostCommitPressureBanner />)
    await flush()

    act(() => dismissNotification(HOST_COMMIT_NOTICE_ID))
    push(warning(2, 88.0))
    expect(pressureNotice()).toBeUndefined()

    push(restartRecommended(3))
    expect(pressureNotice()).toBeDefined()
  })

  it('characterization: a dismissed monitoring-unavailable notice stays dismissed until a reading succeeds', async () => {
    const failing = (seq: number, consecutiveUnavailable: number) =>
      pressure({
        seq,
        reading: { status: 'unavailable', at: 0, reason: 'powershell.exe timed out after 20000 ms' },
        lastOk: null,
        consumers: { status: 'unavailable', reason: 'powershell.exe timed out after 20000 ms' },
        consecutiveUnavailable,
        unavailableReads: seq
      })

    const { push } = installBridge(failing(3, 3))
    render(<HostCommitPressureBanner />)
    await flush()
    expect(unavailableNotice()).toBeDefined()

    act(() => dismissNotification(HOST_COMMIT_UNAVAILABLE_NOTICE_ID))
    push(failing(4, 4))
    expect(unavailableNotice()).toBeUndefined()

    push(pressure({ seq: 5 }))
    push(failing(6, 1))
    push(failing(7, 2))
    expect(unavailableNotice()).toBeUndefined()
    push(failing(8, 3))
    expect(unavailableNotice()).toBeDefined()
  })

  it('a stale initial reading cannot overwrite a newer pushed state', async () => {
    let resolveInitial: (state: DesktopHostCommitPressure) => void = () => undefined
    const initial = new Promise<DesktopHostCommitPressure>(resolve => (resolveInitial = resolve))
    const { push } = installBridge(initial)
    render(<HostCommitPressureBanner />)

    push(pressure({ seq: 5 }))
    resolveInitial(warning(2))
    await flush()
    expect(pressureNotice()).toBeUndefined()

    push(warning(6))
    expect(pressureNotice()).toBeDefined()
  })

  it('repeated unavailable reads while normal raise an honest monitoring-unavailable notice that clears on recovery', async () => {
    const failing = (seq: number, consecutiveUnavailable: number) =>
      pressure({
        seq,
        reading: { status: 'unavailable', at: 0, reason: 'Get-CimInstance: Invalid class' },
        lastOk: null,
        consumers: { status: 'unavailable', reason: 'Get-CimInstance: Invalid class' },
        consecutiveUnavailable,
        unavailableReads: consecutiveUnavailable
      })

    const { push } = installBridge(failing(1, 2))
    render(<HostCommitPressureBanner />)
    await flush()
    expect(unavailableNotice()).toBeUndefined()

    push(failing(2, 3))
    const text = textOf(unavailableNotice())
    expect(text).toContain('Get-CimInstance: Invalid class')
    expect(text).not.toMatch(/(^|[^\d.])0(\.0)?%/)
    expect(pressureNotice()).toBeUndefined()

    push(pressure({ seq: 3 }))
    expect(unavailableNotice()).toBeUndefined()
  })
})
