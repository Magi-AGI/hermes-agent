import { describe, expect, it, vi } from 'vitest'

import {
  type BackendRestartDeps,
  createBackendRestartCommand,
  type RestartSession,
  type RestartWindow
} from './backend-restart-command'
import type { ReopenStep } from './reopen-queue'

// Q7 "Restart backend" work-preservation contract (hardening-pass handoff S2.3, S3, S2.4). Every dependency is
// injected: nothing here stops a backend, opens a window or touches disk.

const sessions: RestartSession[] = [
  {
    sessionId: 'session-a',
    delegations: [
      { id: 'sub-1', label: 'audit the logs' },
      { id: 'sub-2', label: 'draft the fix' }
    ]
  },
  { sessionId: 'session-b', delegations: [] }
]

const windows: RestartWindow[] = [{ windowId: 'w1' }, { windowId: 'w2' }, { windowId: 'w3' }, { windowId: 'w4' }]

function deferred<T>() {
  let resolve!: (value: T) => void

  const promise = new Promise<T>(res => {
    resolve = res
  })

  return { promise, resolve }
}

function harness(overrides: Partial<BackendRestartDeps> = {}) {
  const calls: string[] = []
  // The persisted saved-window list, handed out BY REFERENCE: an in-place mutation by the restart would show here.
  const saved: RestartWindow[] = windows.map(entry => ({ ...entry }))

  const deps: BackendRestartDeps = {
    captureInFlight: vi.fn(async () => {
      calls.push('capture')

      return sessions
    }),
    readSavedWindows: vi.fn(async () => {
      calls.push('read-windows')

      return saved
    }),
    recordInterrupted: vi.fn(async () => {
      calls.push('record')
    }),
    recycle: vi.fn(async () => {
      calls.push('recycle')
    }),
    waitForReady: vi.fn(async () => {
      calls.push('ready')

      return true
    }),
    runEntry: vi.fn(async (entry: RestartWindow): Promise<ReopenStep> => {
      calls.push(`open:${entry.windowId}`)

      return { ok: true }
    }),
    rerunDelegation: vi.fn(async () => undefined),
    log: vi.fn(),
    ...overrides
  }

  return { calls, command: createBackendRestartCommand(deps), deps, saved }
}

describe('createBackendRestartCommand (Q7 restart without losing my place)', () => {
  it('records the in-flight sessions, their delegations and the saved windows before stopping anything', async () => {
    const { calls, command, deps } = harness()

    const outcome = await command.restart()

    expect(calls).toEqual([
      'capture',
      'read-windows',
      'record',
      'recycle',
      'ready',
      'open:w1',
      'open:w2',
      'open:w3',
      'open:w4'
    ])
    expect(deps.recordInterrupted).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({ sessions, windows }))
    expect(outcome).toMatchObject({ kind: 'restarted', restored: 4, total: 4, skipped: [] })
  })

  it.each([
    {
      name: 'the in-flight capture fails',
      overrides: {
        captureInFlight: vi.fn(async (): Promise<RestartSession[]> => {
          throw new Error('status RPC down')
        })
      },
      message: 'status RPC down'
    },
    {
      name: 'the durable record cannot be written',
      overrides: {
        recordInterrupted: vi.fn(async () => {
          throw new Error('disk full')
        })
      },
      message: 'disk full'
    }
  ])('stops nothing when the in-flight record cannot be made ($name)', async ({ message, overrides }) => {
    const { command, deps } = harness(overrides)

    const outcome = await command.restart()

    expect(outcome).toEqual({ kind: 'not-recorded', error: expect.stringContaining(message) })
    expect(deps.captureInFlight).toHaveBeenCalledTimes(1)
    expect(deps.recycle).not.toHaveBeenCalled()
    expect(deps.waitForReady).not.toHaveBeenCalled()
    expect(deps.runEntry).not.toHaveBeenCalled()
    expect(command.phase()).toBe('idle')
  })

  it('reopens the saved windows one at a time, and only once the backend is ready again', async () => {
    const ready = deferred<boolean>()
    const gates = new Map(windows.map(entry => [entry.windowId, deferred<ReopenStep>()]))
    const opened: string[] = []

    const { command, deps } = harness({
      waitForReady: vi.fn(() => ready.promise),
      runEntry: vi.fn((entry: RestartWindow) => {
        opened.push(entry.windowId)

        return gates.get(entry.windowId)!.promise
      })
    })

    const run = command.restart()

    await vi.waitFor(() => expect(deps.waitForReady).toHaveBeenCalled())
    expect(deps.runEntry).not.toHaveBeenCalled()

    ready.resolve(true)

    for (const [index, entry] of windows.entries()) {
      await vi.waitFor(() => expect(opened).toEqual(windows.slice(0, index + 1).map(w => w.windowId)))
      gates.get(entry.windowId)!.resolve({ ok: true })
    }

    await expect(run).resolves.toMatchObject({ kind: 'restarted', restored: 4, total: 4, skipped: [] })
  })

  it('skips a window that times out or is not ready, still reopens the rest, and says which were skipped', async () => {
    const timers: { cleared: boolean; fire: () => void; ms: number }[] = []
    const signals = new Map<string, AbortSignal>()

    const { command, deps } = harness({
      setTimer: (fire, ms) => {
        const timer = { cleared: false, fire, ms }
        timers.push(timer)

        return timer
      },
      clearTimer: handle => {
        ;(handle as { cleared: boolean }).cleared = true
      },
      runEntry: vi.fn(async (entry: RestartWindow, signal: AbortSignal): Promise<ReopenStep> => {
        signals.set(entry.windowId, signal)

        if (entry.windowId === 'w2') {
          // Never reports ready: its 45 s readiness timer is what ends the wait.
          queueMicrotask(() => timers[timers.length - 1]?.fire())

          return new Promise<ReopenStep>(() => undefined)
        }

        return entry.windowId === 'w3' ? { ok: false, profile: null, reason: 'route never became healthy' } : { ok: true }
      })
    })

    const outcome = await command.restart()

    expect(outcome).toMatchObject({
      kind: 'restarted',
      restored: 2,
      total: 4,
      skipped: [{ windowId: 'w2' }, { windowId: 'w3' }]
    })
    expect(deps.runEntry).toHaveBeenCalledTimes(4)
    expect(signals.get('w2')?.aborted).toBe(true)
    expect(timers.every(timer => timer.ms === 45_000)).toBe(true)
    expect(deps.log).toHaveBeenCalledWith(expect.stringMatching(/restored 2 of 4.*w2.*w3/))
  })

  it.each([
    {
      name: 'the stop fails',
      overrides: {
        recycle: vi.fn(async () => {
          throw new Error('teardown failed')
        })
      },
      kind: 'stop-failed'
    },
    { name: 'the backend does not come back', overrides: { waitForReady: vi.fn(async () => false) }, kind: 'not-ready' },
    {
      name: 'one window is not ready',
      overrides: {
        runEntry: vi.fn(
          async (entry: RestartWindow): Promise<ReopenStep> =>
            entry.windowId === 'w2' ? { ok: false, profile: null, reason: 'route never became healthy' } : { ok: true }
        )
      },
      kind: 'restarted'
    }
  ])('keeps the saved-window list intact and resumable when $name', async ({ kind, overrides }) => {
    const { command, deps, saved } = harness(overrides)

    const outcome = await command.restart()

    expect(outcome).toMatchObject({ kind, record: { windows } })
    expect(saved).toEqual(windows)
    expect(vi.mocked(deps.recordInterrupted).mock.calls[0]?.[0]?.windows).toEqual(windows)
  })

  it('reads as restarting, not down, from the first step until the windows are back', async () => {
    const seen: string[] = []
    let phaseDuringStop = 'unset'
    let readPhase = () => 'unset'

    const { command } = harness({
      onPhase: phase => {
        seen.push(phase)
      },
      recycle: vi.fn(async () => {
        phaseDuringStop = readPhase()
      })
    })

    readPhase = () => command.phase()

    await command.restart()

    expect(seen).toEqual(['recording', 'stopping', 'waiting', 'reopening', 'idle'])
    expect(phaseDuringStop).toBe('stopping')
    expect(command.phase()).toBe('idle')
  })

  it('never re-runs interrupted delegations by itself; one explicit re-run dispatches one, once', async () => {
    const { command, deps } = harness()

    const outcome = await command.restart()

    expect(deps.rerunDelegation).not.toHaveBeenCalled()
    expect(outcome).toMatchObject({ kind: 'restarted', record: { sessions } })

    await expect(command.rerunInterrupted('session-a', 'sub-1')).resolves.toBe(true)
    expect(deps.rerunDelegation).toHaveBeenCalledExactlyOnceWith('session-a', { id: 'sub-1', label: 'audit the logs' })

    // A second click, or a delegation the restart never recorded, dispatches nothing.
    await expect(command.rerunInterrupted('session-a', 'sub-1')).resolves.toBe(false)
    await expect(command.rerunInterrupted('session-b', 'sub-9')).resolves.toBe(false)
    expect(deps.rerunDelegation).toHaveBeenCalledTimes(1)
  })

  it('joins a second request made while a restart is running instead of stopping the backend twice', async () => {
    const ready = deferred<boolean>()
    const { command, deps } = harness({ waitForReady: vi.fn(() => ready.promise) })

    const first = command.restart()
    const second = command.restart()

    ready.resolve(true)
    const [firstOutcome, secondOutcome] = await Promise.all([first, second])

    expect(deps.recycle).toHaveBeenCalledTimes(1)
    expect(deps.recordInterrupted).toHaveBeenCalledTimes(1)
    expect(secondOutcome).toBe(firstOutcome)

    // Once it has finished, a new request is a new restart.
    await command.restart()
    expect(deps.recycle).toHaveBeenCalledTimes(2)
  })
})
