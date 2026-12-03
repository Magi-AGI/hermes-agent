// Q7 "Restart backend": the sequence behind a deliberate restart. Record what is in flight, stop the backend through
// the existing recycle seam, wait for it to come back, then reopen the saved windows one at a time. A pure sequencer
// over injected dependencies: it imports no Electron runtime and itself spawns, stops and opens nothing, so it runs
// headlessly like createReopenQueue and createBackendExitRecoveryLatch.
//
// Work-preservation contract (hardening-pass handoff S2.3, S3, S2.4):
// - Record before stopping. The in-flight sessions, their running delegations and the saved-window list reach the
//   durable sink before anything is stopped; if that record cannot be made, nothing is stopped.
// - Interrupted delegations are offered for a one-click re-run (rerunInterrupted). The restart never re-runs them
//   itself: Lake's rule is no automatic re-run of stuck workers.
// - Skip and continue. A window that is not ready, or not ready within its 45 s timeout, is skipped and the windows
//   after it are still opened; the outcome names the skipped ones ("restored N of M"). This deliberately differs
//   from the reopen queue, which halts on a failed window and keeps the rest for Resume (reopen-queue.ts): S3
//   requires a restart to skip that window and continue. Only the queue's per-window opener (runEntry) is reused.
// - Nothing here writes the saved-window list, so a failed or partial restart leaves it intact for Resume.
// - phase() reads as restarting from the first step until the windows are back, so a status surface can say
//   "Restarting backend..." instead of showing an outage.

import type { ReopenStep } from './reopen-queue'

export interface RestartDelegation {
  id: string
  label: string
}

export interface RestartSession {
  delegations: RestartDelegation[]
  sessionId: string
}

export interface RestartWindow {
  windowId: string
}

export interface RestartRecord<W extends RestartWindow = RestartWindow> {
  requestedAt: number
  sessions: RestartSession[]
  windows: W[]
}

export type RestartPhase = 'idle' | 'recording' | 'stopping' | 'waiting' | 'reopening'

export type RestartOutcome<W extends RestartWindow = RestartWindow> =
  | { error: string; kind: 'not-recorded' }
  | { error: string; kind: 'stop-failed'; record: RestartRecord<W> }
  | { kind: 'not-ready'; record: RestartRecord<W> }
  | { kind: 'restarted'; record: RestartRecord<W>; restored: number; skipped: W[]; total: number }

export interface BackendRestartDeps<W extends RestartWindow = RestartWindow> {
  /** Sessions with a running turn, and the delegations each one is running. */
  captureInFlight: () => Promise<RestartSession[]>
  /** The persisted saved-window list. Read only: the restart never writes it. */
  readSavedWindows: () => Promise<W[]>
  /** Durable sink for the record. Resolves once the record is persisted. */
  recordInterrupted: (record: RestartRecord<W>) => Promise<void>
  /** The existing stop seam (recycleOwnedBackend behind hermes:backend:recycle). Must settle. */
  recycle: () => Promise<void>
  /** True once the backend is ready again; false, or a rejection, means it did not come back. Must settle. */
  waitForReady: () => Promise<boolean>
  /** The reopen queue's per-window opener: resolves once the window is verified ready, or says why not. */
  runEntry: (entry: W, signal: AbortSignal) => Promise<ReopenStep>
  /** Re-runs one interrupted delegation. Reached only through rerunInterrupted, an explicit user action. */
  rerunDelegation: (sessionId: string, delegation: RestartDelegation) => Promise<void>
  /** Per-window readiness timeout. S3 names 45 s. */
  windowTimeoutMs?: number
  log?: (message: string) => void
  now?: () => number
  onPhase?: (phase: RestartPhase) => void
  setTimer?: (fire: () => void, ms: number) => unknown
  clearTimer?: (handle: unknown) => void
}

const WINDOW_READY_TIMEOUT_MS = 45_000

const errorText = (error: unknown) => (error instanceof Error ? error.message : String(error))

export function createBackendRestartCommand<W extends RestartWindow = RestartWindow>(deps: BackendRestartDeps<W>) {
  const windowTimeoutMs = deps.windowTimeoutMs ?? WINDOW_READY_TIMEOUT_MS
  const now = deps.now ?? (() => Date.now())
  const setTimer = deps.setTimer ?? ((fire: () => void, ms: number): unknown => setTimeout(fire, ms))
  const clearTimer = deps.clearTimer ?? ((handle: unknown) => clearTimeout(handle as ReturnType<typeof setTimeout>))
  let phase: RestartPhase = 'idle'
  let active: Promise<RestartOutcome<W>> | null = null
  // Delegations a restart stopped mid-run and that have not been re-run yet.
  let rerunnable: { delegation: RestartDelegation; sessionId: string }[] = []

  const enter = (next: RestartPhase) => {
    phase = next
    deps.onPhase?.(next)
  }

  // One window, bounded: a window that never reports ready is given up at the timeout and its readiness probe is
  // aborted, so it cannot hold up the windows after it.
  const openWithin = (entry: W) =>
    new Promise<ReopenStep | 'timed-out'>(resolve => {
      const controller = new AbortController()

      const timer = setTimer(() => {
        controller.abort()
        resolve('timed-out')
      }, windowTimeoutMs)

      deps.runEntry(entry, controller.signal).then(
        step => {
          clearTimer(timer)
          resolve(step)
        },
        (error: unknown) => {
          clearTimer(timer)
          resolve({ ok: false, profile: null, reason: errorText(error) })
        }
      )
    })

  async function run(): Promise<RestartOutcome<W>> {
    enter('recording')
    let record: RestartRecord<W>

    try {
      const [sessions, windows] = await Promise.all([deps.captureInFlight(), deps.readSavedWindows()])

      record = {
        requestedAt: now(),
        sessions: sessions.map(session => ({ ...session, delegations: [...session.delegations] })),
        windows: [...windows]
      }

      await deps.recordInterrupted(record)
    } catch (error) {
      deps.log?.(`restart: in-flight work could not be recorded, so nothing was stopped (${errorText(error)})`)

      return { error: errorText(error), kind: 'not-recorded' }
    }

    enter('stopping')

    try {
      await deps.recycle()
    } catch (error) {
      // A failed stop may have left these delegations running, so they are not offered for re-run: that could start
      // the same work twice. The durable record still lists them.
      deps.log?.(`restart: stopping the backend failed (${errorText(error)}); the saved windows are kept for Resume`)

      return { error: errorText(error), kind: 'stop-failed', record }
    }

    // A later restart adds to the offer instead of replacing it, so an earlier interruption is not dropped.
    rerunnable = [
      ...rerunnable,
      ...record.sessions.flatMap(session =>
        session.delegations.map(delegation => ({ delegation, sessionId: session.sessionId }))
      )
    ]

    enter('waiting')

    if (!(await deps.waitForReady().catch(() => false))) {
      deps.log?.('restart: the backend did not come back; the saved windows are kept for Resume')

      return { kind: 'not-ready', record }
    }

    enter('reopening')
    const skipped: W[] = []
    let restored = 0
    let total = 0

    for (const entry of record.windows) {
      const step = await openWithin(entry)

      // Forgotten on purpose while the restart ran (reopen-queue.ts): neither restored nor skipped.
      if (step === 'skipped') {
        continue
      }

      total += 1

      if (step !== 'timed-out' && step.ok) {
        restored += 1
      } else {
        skipped.push(entry)
      }
    }

    const skippedNote = skipped.length > 0 ? `; skipped: ${skipped.map(entry => entry.windowId).join(', ')}` : ''
    deps.log?.(`restart: restored ${restored} of ${total}${skippedNote}`)

    return { kind: 'restarted', record, restored, skipped, total }
  }

  return {
    phase: (): RestartPhase => phase,

    /** Starts a restart, or joins the one already running: a second request never stops the backend twice. */
    restart(): Promise<RestartOutcome<W>> {
      // Started on a microtask, so `active` is set before any dependency runs (re-entrant calls join too).
      active ??= Promise.resolve()
        .then(run)
        .finally(() => {
          active = null
          enter('idle')
        })

      return active
    },

    /** The one-click re-run of one delegation a restart interrupted. The restart itself never calls this. */
    async rerunInterrupted(sessionId: string, delegationId: string): Promise<boolean> {
      const index = rerunnable.findIndex(item => item.sessionId === sessionId && item.delegation.id === delegationId)

      if (phase !== 'idle' || index < 0) {
        return false
      }

      const { delegation } = rerunnable[index]
      rerunnable = rerunnable.filter((_, position) => position !== index)
      await deps.rerunDelegation(sessionId, delegation)

      return true
    }
  }
}
