import { describe, expect, it, vi } from 'vitest'

import type { RestartWindow } from './backend-restart-command'
import {
  type BackendRestartControlDeps,
  type BackendRestartUi,
  createBackendRestartControl,
  type RestartConfirmOptions,
  restartConfirmOptions,
  restartResultMessage,
  type RestartResultMessage
} from './backend-restart-control'
import type { ReopenStep } from './reopen-queue'

// The "Restart Backend" control around the restart sequencer. Every Electron, backend and window seam is a mock, and
// timers are armed into a list and fired by hand, so nothing waits and nothing real is stopped or opened.

const windows: RestartWindow[] = [{ windowId: 'w1' }, { windowId: 'w2' }, { windowId: 'w3' }]

function harness(overrides: Partial<BackendRestartControlDeps<RestartWindow>> = {}, response = 0) {
  const calls: string[] = []
  const timers: { fire: () => void; ms: number }[] = []

  const deps: BackendRestartControlDeps<RestartWindow> = {
    activeWork: () => ({ count: 0, titles: [] }),
    target: () => ({ profile: 'default', supported: true }),
    isMac: false,
    reopenInProgress: () => false,
    readSavedWindows: () => windows,
    writeRecord: vi.fn(async () => {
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
    setTimer: (fire, ms) => {
      const timer = { fire, ms }
      timers.push(timer)

      return timer
    },
    clearTimer: () => undefined,
    ...overrides
  }

  const ui = {
    confirm: vi.fn(async (_options: RestartConfirmOptions) => {
      calls.push('confirm')

      return response
    }),
    inform: vi.fn((_message: RestartResultMessage) => undefined)
  } satisfies BackendRestartUi

  return { calls, control: createBackendRestartControl(deps), deps, timers, ui }
}

describe('createBackendRestartControl (Q7 "Restart Backend" control)', () => {
  it('asks first, with Cancel as the default and the Escape answer, and cancelling stops nothing', async () => {
    const { calls, control, deps, ui } = harness({}, 1)

    await expect(control.request(ui)).resolves.toEqual({ kind: 'cancelled' })

    expect(ui.confirm.mock.calls[0]?.[0]).toMatchObject({
      buttons: ['Restart Backend', 'Cancel'],
      cancelId: 1,
      defaultId: 1,
      noLink: true,
      type: 'warning'
    })
    expect(calls).toEqual(['confirm'])
    expect(deps.writeRecord).not.toHaveBeenCalled()
    expect(deps.recycle).not.toHaveBeenCalled()
    expect(ui.inform).not.toHaveBeenCalled()
  })

  it('names the one backend it restarts, lists the chats still answering, and promises nothing for their work', () => {
    const options = restartConfirmOptions(
      { count: 6, titles: ['Plan the move', 'Fix CI', 'Draft memo', 'Audit logs', 'Ship notes'] },
      'work'
    )

    expect(options.message).toBe('Hermes is still working on 6 chats.')
    expect(options.detail).toContain('Chats still answering, across all profiles:')
    expect(options.detail).toContain('• Plan the move')
    expect(options.detail).toContain('• 2 more')
    expect(options.detail).toContain('the main backend on this computer (profile "work")')
    expect(options.detail).toContain('A profile that runs its own separate backend is not restarted.')
    expect(options.detail).toContain('any work they have not finished writing is lost')
    expect(options.detail).toContain('Hermes does not re-run them')
    expect(options.detail).not.toMatch(/\b(preserved|will be kept|will be saved|is saved|are saved|recovered|resumed)\b/i)
  })

  it('refuses a backend it cannot restart before asking anything, and says why', async () => {
    const reason = 'The main profile ("default") uses a backend that runs on another machine (over SSH).'
    const { calls, control, deps, ui } = harness({ target: () => ({ reason, supported: false }) })

    await expect(control.request(ui)).resolves.toEqual({ kind: 'unsupported', reason })

    expect(ui.confirm).not.toHaveBeenCalled()
    expect(calls).toEqual([])
    expect(deps.writeRecord).not.toHaveBeenCalled()
    expect(deps.recycle).not.toHaveBeenCalled()
    expect(ui.inform).toHaveBeenCalledWith(
      expect.objectContaining({ detail: reason, message: "Restart Backend can't restart this backend." })
    )
  })

  it('persists the record (backend, saved windows, chats mid-turn, what was not captured) before stopping', async () => {
    let persist!: () => void

    const { calls, control, deps, ui } = harness({
      activeWork: () => ({ count: 1, titles: ['Fix CI'] }),
      writeRecord: vi.fn((_text: string) => {
        calls.push('record')

        return new Promise<void>(resolve => {
          persist = resolve
        })
      })
    })

    const run = control.request(ui)

    // The sink has the record but has not finished writing it: nothing may be stopped yet.
    await vi.waitFor(() => expect(deps.writeRecord).toHaveBeenCalled())
    expect(deps.recycle).not.toHaveBeenCalled()

    persist()

    await expect(run).resolves.toEqual({ kind: 'restarted', profile: 'default', restored: 3, skipped: [], total: 3 })
    expect(calls).toEqual(['confirm', 'record', 'recycle', 'ready', 'open:w1', 'open:w2', 'open:w3'])

    const written = JSON.parse(vi.mocked(deps.writeRecord).mock.calls[0]?.[0] ?? '{}')

    expect(written).toMatchObject({
      backend: { profile: 'default' },
      chatsMidTurn: { count: 1, titles: ['Fix CI'] },
      windows
    })
    expect(written.notCaptured).toEqual(expect.arrayContaining([expect.stringContaining('subagents')]))
    expect(ui.inform).toHaveBeenCalledWith(
      expect.objectContaining({
        message: 'The backend for profile "default" restarted. Restored 3 of 3 windows.',
        type: 'info'
      })
    )
  })

  it('stops nothing, and says so, when the record cannot be written', async () => {
    const { control, deps, ui } = harness({
      writeRecord: vi.fn(async () => {
        throw new Error('disk full')
      })
    })

    await expect(control.request(ui)).resolves.toEqual({ error: 'disk full', kind: 'not-recorded' })

    expect(deps.recycle).not.toHaveBeenCalled()
    expect(deps.runEntry).not.toHaveBeenCalled()
    expect(ui.inform).toHaveBeenCalledWith(
      expect.objectContaining({ message: 'The backend was not restarted.', type: 'warning' })
    )
    expect(ui.inform.mock.calls[0]?.[0].detail).toContain('stopped nothing')
  })

  it('reports a stop that never finishes as a failed stop, points to relaunching, and never to restarting again', async () => {
    const { control, deps, timers, ui } = harness({
      recycle: vi.fn(() => {
        // The teardown hangs; its stop timer, the latest one armed, is what ends the wait.
        queueMicrotask(() => timers[timers.length - 1]?.fire())

        return new Promise<unknown>(() => undefined)
      })
    })

    await expect(control.request(ui)).resolves.toMatchObject({
      error: expect.stringContaining('did not finish'),
      kind: 'stop-failed',
      profile: 'default'
    })

    expect(timers[timers.length - 1]?.ms).toBe(60_000)
    expect(deps.waitForReady).not.toHaveBeenCalled()
    expect(deps.runEntry).not.toHaveBeenCalled()

    const message = ui.inform.mock.calls[0]?.[0]

    expect(message?.message).toBe('Stopping the backend for profile "default" failed.')
    expect(message?.detail).toContain('quit Hermes completely and start it again')
    // The first teardown may still be running: a second restart now would overlap it.
    expect(message?.detail).not.toMatch(/try Restart Backend again/i)
  })

  it('reports a backend that does not come back as not ready, aborting the probe, without reopening', async () => {
    let probeSignal: AbortSignal | undefined

    const { control, deps, timers, ui } = harness({
      waitForReady: vi.fn((signal: AbortSignal) => {
        probeSignal = signal
        queueMicrotask(() => timers[timers.length - 1]?.fire())

        return new Promise<boolean>(() => undefined)
      })
    })

    await expect(control.request(ui)).resolves.toEqual({ kind: 'not-ready', profile: 'default' })

    expect(probeSignal?.aborted).toBe(true)
    expect(timers[timers.length - 1]?.ms).toBe(180_000)
    expect(deps.runEntry).not.toHaveBeenCalled()

    const message = ui.inform.mock.calls[0]?.[0]

    expect(message?.message).toBe('The backend for profile "default" did not come back.')
    expect(message?.detail).toContain('quit Hermes completely and start it again')
  })

  it('points to the reopen command that exists on this platform: the palette, or the macOS Window menu', () => {
    const elsewhere = restartResultMessage({ kind: 'not-ready', profile: 'default' }, false)

    expect(elsewhere?.detail).toContain('"Reopen saved session windows" in the command palette')
    expect(elsewhere?.detail).not.toContain('Window >')

    const mac = restartResultMessage({ kind: 'not-ready', profile: 'default' }, true)

    expect(mac?.detail).toContain('Window > Reopen Saved Session Windows')
  })

  it('skips a window that is not ready, still opens the ones after it, and names the skipped one', async () => {
    const { control, deps, ui } = harness({
      runEntry: vi.fn(
        async (entry: RestartWindow): Promise<ReopenStep> =>
          entry.windowId === 'w2' ? { ok: false, profile: null, reason: 'never became ready' } : { ok: true }
      )
    })

    await expect(control.request(ui)).resolves.toEqual({
      kind: 'restarted',
      profile: 'default',
      restored: 2,
      skipped: ['w2'],
      total: 3
    })

    expect(deps.runEntry).toHaveBeenCalledWith({ windowId: 'w3' })

    const message = ui.inform.mock.calls[0]?.[0]

    expect(message).toMatchObject({
      message: 'The backend for profile "default" restarted. Restored 2 of 3 windows.',
      type: 'warning'
    })
    expect(message?.detail).toContain('• w2')
    expect(message?.detail).toContain('"Reopen saved session windows" in the command palette')
  })

  it('does not start while saved windows are being reopened, or while another request is still open', async () => {
    const reopening = harness({ reopenInProgress: () => true })

    await expect(reopening.control.request(reopening.ui)).resolves.toEqual({ kind: 'reopen-running' })
    expect(reopening.ui.confirm).not.toHaveBeenCalled()
    expect(reopening.deps.recycle).not.toHaveBeenCalled()

    let answer!: (response: number) => void
    const { control, deps, ui } = harness()

    ui.confirm.mockImplementationOnce(
      () =>
        new Promise<number>(resolve => {
          answer = resolve
        })
    )

    const first = control.request(ui)

    await expect(control.request(ui)).resolves.toEqual({ kind: 'already-restarting' })

    answer(0)

    await expect(first).resolves.toMatchObject({ kind: 'restarted' })
    expect(deps.recycle).toHaveBeenCalledTimes(1)
  })

  // Codex MAJOR-1 (fixed): the 60 s bound ends the wait for a stop, not the stop itself.
  it('starts no second teardown while a timed-out stop is still running, and allows one once it ends', async () => {
    let endFirstStop!: () => void
    let stops = 0

    const { control, deps, timers, ui } = harness({
      recycle: vi.fn(() => {
        stops += 1

        if (stops > 1) {
          return Promise.resolve()
        }

        // The first teardown outlives its bound: its stop timer (the latest one armed) ends only the wait.
        queueMicrotask(() => timers[timers.length - 1]?.fire())

        return new Promise<void>(resolve => {
          endFirstStop = resolve
        })
      })
    })

    await expect(control.request(ui)).resolves.toMatchObject({ kind: 'stop-failed' })

    // That teardown is still running, so a second request must not stop the backend again.
    const second = await control.request(ui)

    expect(deps.recycle).toHaveBeenCalledTimes(1)
    expect(deps.writeRecord).toHaveBeenCalledTimes(1)
    expect(second).toEqual({ kind: 'already-restarting' })

    // Once it has really ended, a new request is a new restart.
    endFirstStop()
    await new Promise(resolve => setTimeout(resolve, 0))

    await expect(control.request(ui)).resolves.toMatchObject({ kind: 'restarted' })
    expect(deps.recycle).toHaveBeenCalledTimes(2)
  })

  // Codex MAJOR-2 (fixed): the reopen check ran once, before the confirm; it now runs again after it.
  it('stops nothing when saved windows started reopening while the confirm was open', async () => {
    let reopening = false
    const { control, deps, ui } = harness({ reopenInProgress: () => reopening })

    // "Reopen saved session windows" is started from another window before this confirm is answered.
    ui.confirm.mockImplementationOnce(async () => {
      reopening = true

      return 0
    })

    const result = await control.request(ui)

    expect(deps.recycle).not.toHaveBeenCalled()
    expect(deps.writeRecord).not.toHaveBeenCalled()
    expect(deps.runEntry).not.toHaveBeenCalled()
    expect(result).toEqual({ kind: 'reopen-running' })
  })
})

// Q7B: the result names the chats the restart stopped mid-turn, as the confirm named them, bounded the same way.
describe('the Restart Backend result names the chats a restart stopped mid-turn (Q7B)', () => {
  const work = { count: 6, titles: ['Plan the move', 'Fix CI', 'Draft memo', 'Audit logs', 'Ship notes'] }
  const promises = /\b(preserved|will be kept|will be saved|is saved|are saved|recovered|resumed)\b/i

  it('names the chats it stopped mid-turn in the result, not only in the confirm', async () => {
    const { control, ui } = harness({ activeWork: () => work })

    await expect(control.request(ui)).resolves.toMatchObject({ kind: 'restarted' })

    const detail = ui.inform.mock.calls[0]?.[0]?.detail

    expect(detail).toContain('• Fix CI')
    expect(detail).toContain('• 2 more')
    // Bounded like the confirm: four titles, then the rest (one more titled, one untitled) as "2 more".
    expect(detail).not.toContain('Ship notes')
    expect(detail).not.toMatch(promises)
  })

  it('names the stopped chats when the backend does not come back', async () => {
    const { control, ui } = harness({ activeWork: () => work, waitForReady: vi.fn(async () => false) })

    await expect(control.request(ui)).resolves.toMatchObject({ kind: 'not-ready' })

    const detail = ui.inform.mock.calls[0]?.[0]?.detail

    expect(detail).toContain('• Fix CI')
    expect(detail).toContain('• 2 more')
    expect(detail).not.toMatch(promises)
  })

  it('renders the chats a result carries when the message is built from the result alone', () => {
    const message = restartResultMessage(
      {
        interrupted: { count: 2, titles: ['A', 'B'] },
        kind: 'restarted',
        profile: 'default',
        restored: 1,
        skipped: [],
        total: 1
      },
      false
    )

    expect(message?.detail).toContain('• A')
    expect(message?.detail).toContain('• B')
  })
})

// Q7C: the restart dialogs make the record discoverable. The confirm reads the last one back; the result names it.
describe('the Restart Backend dialogs show where the restart record is and what it says (Q7C)', () => {
  const at = 'C:/userData/backend-restart-record.json'

  it('reads the last record back into the confirm, and cancelling still stops nothing', async () => {
    const readLastRecord = vi.fn(async () => ({ path: at, status: 'none' as const }))
    const { control, deps, ui } = harness({ readLastRecord }, 1)

    await expect(control.request(ui)).resolves.toEqual({ kind: 'cancelled' })

    const detail = ui.confirm.mock.calls[0]?.[0]?.detail

    expect(readLastRecord).toHaveBeenCalledTimes(1)
    expect(detail).toContain('There is no backend restart record right now.')
    expect(detail).toContain(at)
    expect(deps.recycle).not.toHaveBeenCalled()
  })

  it('names where the record was written in the result, and the reply carries neither it nor the chats', async () => {
    const { control, ui } = harness({ activeWork: () => ({ count: 1, titles: ['Fix CI'] }), recordLocation: at })

    // The exact shape: no interrupted chats (stripped since Q7B) and no record location in what goes back over IPC.
    await expect(control.request(ui)).resolves.toEqual({
      kind: 'restarted',
      profile: 'default',
      restored: 3,
      skipped: [],
      total: 3
    })

    expect(ui.inform.mock.calls[0]?.[0]?.detail).toContain(`Hermes wrote a record of this restart to: ${at}`)
  })
})

// Q7C review dispositions: a failing reader costs only its section, and every result after a write names the record.
describe('the Restart Backend record in the dialogs, after review (Q7C)', () => {
  const at = 'C:/userData/backend-restart-record.json'

  it('loses only the record section when a reader throws or rejects, and logs that without the error text', async () => {
    const failures = [
      () => {
        throw new Error('EACCES: open C:\\Users\\someone\\record.json')
      },
      () => Promise.reject(new Error('EACCES: open C:\\Users\\someone\\record.json'))
    ]

    for (const readLastRecord of failures) {
      const log = vi.fn()
      const { control, deps, ui } = harness({ log, readLastRecord }, 1)

      await expect(control.request(ui)).resolves.toEqual({ kind: 'cancelled' })

      expect(ui.confirm).toHaveBeenCalledTimes(1)
      expect(ui.confirm.mock.calls[0]?.[0]?.detail).not.toContain('restart record')
      expect(deps.recycle).not.toHaveBeenCalled()
      expect(log).toHaveBeenCalledTimes(1)
      expect(String(log.mock.calls[0]?.[0])).not.toContain('someone')
    }
  })

  it('names the record after every restart that wrote one, and not when none was written', async () => {
    const line = `Hermes wrote a record of this restart to: ${at}`

    const notReady = harness({
      activeWork: () => ({ count: 6, titles: ['Plan the move', 'Fix CI'] }),
      recordLocation: at,
      waitForReady: vi.fn(async () => false)
    })

    // Strict: a backend that did not come back replies with neither the chats nor the record location.
    await expect(notReady.control.request(notReady.ui)).resolves.toEqual({ kind: 'not-ready', profile: 'default' })
    expect(notReady.ui.inform.mock.calls[0]?.[0]?.detail).toContain(line)

    const stopFailed = harness({
      recordLocation: at,
      recycle: vi.fn(async () => {
        throw new Error('teardown failed')
      })
    })

    await expect(stopFailed.control.request(stopFailed.ui)).resolves.toMatchObject({ kind: 'stop-failed' })
    expect(stopFailed.ui.inform.mock.calls[0]?.[0]?.detail).toContain(line)

    const notRecorded = harness({
      recordLocation: at,
      writeRecord: vi.fn(async () => {
        throw new Error('disk full')
      })
    })

    await expect(notRecorded.control.request(notRecorded.ui)).resolves.toEqual({
      error: 'disk full',
      kind: 'not-recorded'
    })
    expect(notRecorded.ui.inform.mock.calls[0]?.[0]?.detail).not.toContain(at)
  })
})
