// The "Restart Backend" control (Q7): the confirm, the run and the result message around the restart sequencer
// (backend-restart-command.ts). Electron-free and dependency-injected: main.ts supplies the dialogs, the restart
// target, the existing recycle seam, the readiness probe, the saved-window reader and the reopen queue's
// per-window opener. The sequencing itself lives only in the sequencer.
//
// What a restart keeps, and what it cannot keep (the copy below says exactly this, and promises nothing more):
// - It restarts one backend: the main backend Hermes runs on this computer. Anything else (a backend on another
//   machine, or a main backend a Hermes update is restoring) is refused before anything is asked.
// - The saved-window list is written to the durable record before anything is stopped, never edited, and reopened
//   afterwards; a window that is not ready in time is skipped and the rest continue.
// - Chats still answering are known only as the quit guard knows them (quit-guard.ts ActiveWork: a count and titles,
//   no session ids, across every profile). They are listed in the confirm and written to the record; the ones this
//   backend runs are stopped mid-turn, as a quit stops them, and nothing re-runs them.
// - Running helper agents (subagents) are not visible to the desktop at all. They are stopped with their chat and are
//   neither recorded nor re-run: no control calls rerunInterrupted, and the re-run port refuses.
// - The Window menu exists only on macOS (application-menu-startup.ts); every hint names the command palette
//   elsewhere.

import {
  createBackendRestartCommand,
  type RestartOutcome,
  type RestartRecord,
  type RestartWindow
} from './backend-restart-command'
import { type BackendRestartRecordReadback, restartRecordLines } from './backend-restart-record'
import type { ActiveWork } from './quit-guard'
import type { ReopenStep } from './reopen-queue'

const MAX_LISTED = 4
const STOP_TIMEOUT_MS = 60_000
// Covers a cold respawn of the primary backend plus waitForHermesReady's own 45 s health deadline (backend-health.ts).
const READY_TIMEOUT_MS = 180_000
const TITLE = 'Restart Backend'
// Quitting stops the backend with the app, and starting Hermes starts a new one: the way out when this command is
// stuck. Never "try Restart Backend again" after a failed stop: the first teardown may still be running.
const RELAUNCH_HINT = 'If it stays stuck, quit Hermes completely and start it again.'

/** Where "Reopen saved session windows" lives on this platform: only macOS has the Window menu. */
export function reopenCommandPlace(isMac: boolean): string {
  return isMac
    ? 'Window > Reopen Saved Session Windows'
    : '"Reopen saved session windows" in the command palette (Ctrl+K by default)'
}

/** The one backend this command restarts, or why it cannot restart the one in use. */
export type RestartTarget = { profile: string; supported: true } | { reason: string; supported: false }

export interface RestartConfirmOptions {
  buttons: string[]
  cancelId: number
  defaultId: number
  detail: string
  message: string
  noLink: boolean
  title: string
  type: 'warning'
}

export interface RestartResultMessage {
  detail: string
  message: string
  title: string
  type: 'info' | 'warning'
}

/** How a request reaches the user: main.ts backs both with dialog.showMessageBox(parent, …). */
export interface BackendRestartUi {
  /** Resolves the index of the clicked button. */
  confirm: (options: RestartConfirmOptions) => Promise<number>
  inform: (message: RestartResultMessage) => unknown
}

/**
 * What a request ended in. `interrupted` (restarted, not-ready) is the chats that were mid-turn when the restart began,
 * as the quit guard reported them across every window and profile: the result dialog names them. It is optional
 * because request() takes it off the result it returns, which main.ts sends back over IPC to the window that asked.
 */
export type BackendRestartResult =
  | { kind: 'already-restarting' }
  | { kind: 'cancelled' }
  | { interrupted?: ActiveWork; kind: 'not-ready'; profile: string }
  | { error: string; kind: 'not-recorded' }
  | { kind: 'reopen-running' }
  | { interrupted?: ActiveWork; kind: 'restarted'; profile: string; restored: number; skipped: string[]; total: number }
  | { error: string; kind: 'stop-failed'; profile: string }
  | { kind: 'unsupported'; reason: string }

export interface BackendRestartControlDeps<W extends RestartWindow> {
  /** The quit guard's merged report of chats running a turn, across every window and profile. */
  activeWork: () => ActiveWork
  /** The backend this command would restart, read before anything is asked. */
  target: () => RestartTarget
  /** Only macOS has the Window menu; elsewhere the command palette is the way to its commands. */
  isMac: boolean
  /** True while "Reopen Saved Session Windows" runs: a restart under it would open windows from two loops at once. */
  reopenInProgress: () => boolean
  /** The persisted saved-window list. Read only. */
  readSavedWindows: () => W[]
  /** Persists the restart record. Throws when it cannot, and then nothing is stopped. */
  writeRecord: (text: string) => Promise<void>
  /** The existing teardown seam. Teardown only: the respawn follows the renderers' reconnect. */
  recycle: () => Promise<unknown>
  /** Resolves true once the respawned backend answers its health check. */
  waitForReady: (signal: AbortSignal) => Promise<boolean>
  /** The reopen queue's per-window opener. It takes no signal. */
  runEntry: (entry: W) => Promise<ReopenStep>
  /**
   * Reads the last restart record back (backend-restart-record.ts) for the confirm. main.ts passes one that is bounded
   * in size and time and never rejects; one that throws or rejects only costs the confirm its record section.
   */
  readLastRecord?: () => Promise<BackendRestartRecordReadback>
  /** Where main.ts writes the record: the result names it once a restart has written one. */
  recordLocation?: string
  /** A name the user can recognise for a skipped window. */
  describeWindow?: (entry: W) => string
  log?: (message: string) => void
  now?: () => number
  stopTimeoutMs?: number
  readyTimeoutMs?: number
  setTimer?: (fire: () => void, ms: number) => unknown
  clearTimer?: (handle: unknown) => void
}

const chats = (count: number) => (count === 1 ? '1 chat' : `${count} chats`)

/** Chats mid-turn as bullets: at most MAX_LISTED titles, then the rest (untitled ones too) as "N more". */
function chatLines(work: ActiveWork): string[] {
  const titles = work.titles.slice(0, MAX_LISTED)
  const lines = titles.map(title => `• ${title}`)
  const remaining = work.count - titles.length

  if (remaining > 0) {
    lines.push(remaining === 1 ? '• 1 more' : `• ${remaining} more`)
  }

  return lines
}

/**
 * The confirm. Cancel is the default and the Escape answer, so a stray Enter or Escape never restarts. With lastRecord
 * it ends with where the last restart record is and what it says (backend-restart-record.ts).
 */
export function restartConfirmOptions(
  work: ActiveWork,
  profile: string,
  lastRecord?: BackendRestartRecordReadback
): RestartConfirmOptions {
  const lines = chatLines(work)

  return {
    buttons: ['Restart Backend', 'Cancel'],
    cancelId: 1,
    defaultId: 1,
    detail: [
      ...(lines.length > 0 ? ['Chats still answering, across all profiles:', lines.join('\n'), ''] : []),
      `Hermes will stop the main backend on this computer (profile "${profile}"), start it again, and then reopen your saved windows. A profile that runs its own separate backend is not restarted.`,
      'Chats this backend is running are stopped mid-turn: any work they have not finished writing is lost, and helper agents (subagents) they run are stopped. Hermes does not re-run them.',
      'Your saved window list is kept either way.',
      ...(lastRecord ? ['', ...restartRecordLines(lastRecord)] : [])
    ].join('\n'),
    message: work.count > 0 ? `Hermes is still working on ${chats(work.count)}.` : 'Restart the Hermes backend?',
    noLink: true,
    title: TITLE,
    type: 'warning'
  }
}

/** The durable record. What the desktop cannot see is named, never written down as "nothing was running". */
export function restartRecordText<W extends RestartWindow>(
  record: RestartRecord<W>,
  work: ActiveWork,
  profile: string
): string {
  return JSON.stringify(
    {
      version: 1,
      requestedAt: new Date(record.requestedAt).toISOString(),
      backend: { profile, where: 'this computer' },
      chatsMidTurn: { count: work.count, titles: work.titles },
      notCaptured: ['session ids of the chats mid-turn', 'running helper agents (subagents)'],
      sessions: record.sessions,
      windows: record.windows
    },
    null,
    2
  )
}

/**
 * The chats that were mid-turn when the restart began, for the result: named as the confirm named them, and across all
 * profiles as the confirm says, because the quit guard's report carries no profile. Nothing when there were none.
 * Untitled chats are counted but not listed, so the count never drops below the titles listed.
 */
function interruptedLines(work: ActiveWork | undefined): string[] {
  const titles = work?.titles ?? []
  const count = Math.max(work?.count ?? 0, titles.length)

  if (count === 0) {
    return []
  }

  return [
    `${chats(count)} ${count === 1 ? 'was' : 'were'} still answering when the restart began, across all profiles:`,
    ...chatLines({ count, titles }),
    '',
    'Chats this backend was running were stopped mid-turn: any work they had not finished writing is lost, and helper agents (subagents) they ran were stopped. Hermes does not re-run them.'
  ]
}

/** A result detail, then (after a blank line) the chats the restart interrupted, when there were any. */
function withInterrupted(lines: string[], work: ActiveWork | undefined): string {
  const section = interruptedLines(work)

  return [...lines, ...(lines.length > 0 && section.length > 0 ? [''] : []), ...section].join('\n')
}

type ResultOf<K extends BackendRestartResult['kind']> = Extract<BackendRestartResult, { kind: K }>

const RESULT_MESSAGES: {
  [K in BackendRestartResult['kind']]: (result: ResultOf<K>, reopenPlace: string) => null | RestartResultMessage
} = {
  'already-restarting': () => ({
    detail: 'Wait for it to finish.',
    message: 'A backend restart is already running.',
    title: TITLE,
    type: 'info'
  }),
  cancelled: () => null,
  'not-ready': (result, reopenPlace) => ({
    detail: withInterrupted(
      [
        'It may still be starting, or it may have failed to start. Give it a minute.',
        RELAUNCH_HINT,
        `Your saved windows are unchanged: once the backend is back, reopen them with ${reopenPlace}.`
      ],
      result.interrupted
    ),
    message: `The backend for profile "${result.profile}" did not come back.`,
    title: TITLE,
    type: 'warning'
  }),
  'not-recorded': result => ({
    detail: `Hermes could not save the restart record, so it stopped nothing.\n\n${result.error}`,
    message: 'The backend was not restarted.',
    title: TITLE,
    type: 'warning'
  }),
  'reopen-running': () => ({
    detail: 'Restart the backend once that has finished.',
    message: 'Saved windows are still being reopened.',
    title: TITLE,
    type: 'info'
  }),
  restarted: (result, reopenPlace) => {
    const restarted = `The backend for profile "${result.profile}" restarted.`

    if (result.total === 0) {
      return {
        detail: withInterrupted(['There were no saved windows to reopen.'], result.interrupted),
        message: restarted,
        title: TITLE,
        type: 'info'
      }
    }

    const message = `${restarted} Restored ${result.restored} of ${result.total} windows.`

    if (result.skipped.length === 0) {
      return { detail: withInterrupted([], result.interrupted), message, title: TITLE, type: 'info' }
    }

    return {
      detail: withInterrupted(
        [
          'Skipped (not ready in time, or could not be opened):',
          ...result.skipped.map(name => `• ${name}`),
          '',
          `They stay in your saved windows: ${reopenPlace} tries them again.`
        ],
        result.interrupted
      ),
      message,
      title: TITLE,
      type: 'warning'
    }
  },
  'stop-failed': (result, reopenPlace) => ({
    detail: [
      result.error,
      '',
      'Your saved windows are unchanged.',
      RELAUNCH_HINT,
      `Once the backend is back, reopen your windows with ${reopenPlace}.`
    ].join('\n'),
    message: `Stopping the backend for profile "${result.profile}" failed.`,
    title: TITLE,
    type: 'warning'
  }),
  unsupported: result => ({
    detail: result.reason,
    message: "Restart Backend can't restart this backend.",
    title: TITLE,
    type: 'info'
  })
}

export function restartResultMessage(result: BackendRestartResult, isMac: boolean): null | RestartResultMessage {
  return (RESULT_MESSAGES[result.kind] as (value: BackendRestartResult, place: string) => null | RestartResultMessage)(
    result,
    reopenCommandPlace(isMac)
  )
}

/** The last record for the confirm. A reader that throws or rejects costs only the section, logged without its error. */
async function readLastRecordFor<W extends RestartWindow>(
  deps: BackendRestartControlDeps<W>
): Promise<BackendRestartRecordReadback | undefined> {
  try {
    return await deps.readLastRecord?.()
  } catch {
    // The error itself is not logged: an OS error can carry paths and names.
    deps.log?.('the last restart record could not be read for the confirm, so it shows without it')

    return undefined
  }
}

/** Every restart that got as far as writing its record says where that record is. */
function withRecordLocation(
  message: null | RestartResultMessage,
  result: BackendRestartResult,
  location: string | undefined
): null | RestartResultMessage {
  const recorded = result.kind === 'restarted' || result.kind === 'not-ready' || result.kind === 'stop-failed'

  if (!message || !location || !recorded) {
    return message
  }

  const line = `Hermes wrote a record of this restart to: ${location}`

  return { ...message, detail: message.detail ? `${message.detail}\n\n${line}` : line }
}

/** The result request() returns: the chat titles belong to the dialog, not to one window's IPC reply. */
function withoutInterrupted(result: BackendRestartResult): BackendRestartResult {
  if (result.kind !== 'restarted' && result.kind !== 'not-ready') {
    return result
  }

  const returned = { ...result }
  delete returned.interrupted

  return returned
}

export function createBackendRestartControl<W extends RestartWindow>(deps: BackendRestartControlDeps<W>) {
  const setTimer = deps.setTimer ?? ((fire: () => void, ms: number): unknown => setTimeout(fire, ms))
  const clearTimer = deps.clearTimer ?? ((handle: unknown) => clearTimeout(handle as ReturnType<typeof setTimeout>))
  const describe = deps.describeWindow ?? ((entry: W) => entry.windowId)
  let recordedWork: ActiveWork = { count: 0, titles: [] }
  let targetProfile = ''
  let requesting = false
  // The teardown the sequencer last started, until it settles. The stop bound below ends only the wait for it, not
  // the teardown itself, so a new restart must not start a second teardown while this one is still running.
  let stopInFlight: null | Promise<unknown> = null

  // Bounded: a teardown that never finishes is reported as a failed stop instead of leaving the restart hanging.
  const stopWithin = () =>
    new Promise<void>((resolve, reject) => {
      const ms = deps.stopTimeoutMs ?? STOP_TIMEOUT_MS
      const timer = setTimer(() => reject(new Error(`stopping the backend did not finish within ${ms / 1000} s`)), ms)
      const stop = deps.recycle()
      stopInFlight = stop

      const settled = () => {
        if (stopInFlight === stop) {
          stopInFlight = null
        }
      }

      stop.then(
        () => {
          settled()
          clearTimer(timer)
          resolve()
        },
        (error: unknown) => {
          settled()
          clearTimer(timer)
          reject(error)
        }
      )
    })

  // Bounded: a backend that never answers is reported as not ready, and its probe is aborted.
  const readyWithin = () =>
    new Promise<boolean>(resolve => {
      const controller = new AbortController()

      const timer = setTimer(() => {
        controller.abort()
        resolve(false)
      }, deps.readyTimeoutMs ?? READY_TIMEOUT_MS)

      deps.waitForReady(controller.signal).then(
        ready => {
          clearTimer(timer)
          resolve(ready)
        },
        () => {
          clearTimer(timer)
          resolve(false)
        }
      )
    })

  const command = createBackendRestartCommand<W>({
    // The desktop knows chats mid-turn only by count and title (no session ids) and sees no helper agents, so this
    // returns no RestartSession entries; the record carries the count and titles and names what was not captured.
    captureInFlight: async () => {
      recordedWork = deps.activeWork()

      return []
    },
    readSavedWindows: async () => deps.readSavedWindows(),
    recordInterrupted: record => deps.writeRecord(restartRecordText(record, recordedWork, targetProfile)),
    recycle: stopWithin,
    waitForReady: readyWithin,
    runEntry: entry => deps.runEntry(entry),
    // No backend call can re-run an interrupted helper agent yet, and no control calls rerunInterrupted.
    rerunDelegation: () => Promise.reject(new Error('re-running interrupted helper agents is not available')),
    log: deps.log,
    now: deps.now,
    setTimer,
    clearTimer
  })

  const fromOutcome: {
    [K in RestartOutcome['kind']]: (
      outcome: Extract<RestartOutcome<W>, { kind: K }>,
      profile: string,
      interrupted: ActiveWork
    ) => BackendRestartResult
  } = {
    'not-ready': (_outcome, profile, interrupted) => ({ interrupted, kind: 'not-ready', profile }),
    'not-recorded': outcome => ({ error: outcome.error, kind: 'not-recorded' }),
    restarted: (outcome, profile, interrupted) => ({
      interrupted,
      kind: 'restarted',
      profile,
      restored: outcome.restored,
      skipped: outcome.skipped.map(describe),
      total: outcome.total
    }),
    'stop-failed': (outcome, profile) => ({ error: outcome.error, kind: 'stop-failed', profile })
  }

  async function run(ui: BackendRestartUi): Promise<BackendRestartResult> {
    // A timed-out stop was reported as failed, but its teardown may still be running: no second one until it ends.
    if (command.phase() !== 'idle' || stopInFlight !== null) {
      return { kind: 'already-restarting' }
    }

    const target = deps.target()

    if (target.supported !== true) {
      return { kind: 'unsupported', reason: target.reason }
    }

    if (deps.reopenInProgress()) {
      return { kind: 'reopen-running' }
    }

    // The last restart record, read back for the confirm: no reader, no section.
    const lastRecord = await readLastRecordFor(deps)

    if ((await ui.confirm(restartConfirmOptions(deps.activeWork(), target.profile, lastRecord))) !== 0) {
      return { kind: 'cancelled' }
    }

    // The confirm can stay open for a while: "Reopen Saved Session Windows" may have started from another window
    // meanwhile, so the check runs again before anything is stopped.
    if (deps.reopenInProgress()) {
      return { kind: 'reopen-running' }
    }

    targetProfile = target.profile
    const outcome = await command.restart()

    const toResult = fromOutcome[outcome.kind] as (
      value: RestartOutcome<W>,
      profile: string,
      interrupted: ActiveWork
    ) => BackendRestartResult

    // recordedWork is what this restart's captureInFlight read. The sequencer captures before it writes the record or
    // stops anything, so a restarted or not-ready outcome always comes with this restart's own report.
    return toResult(outcome, target.profile, recordedWork)
  }

  return {
    /** The Window menu item (macOS only) and the command palette both land here. One request at a time. */
    async request(ui: BackendRestartUi): Promise<BackendRestartResult> {
      if (requesting) {
        const result: BackendRestartResult = { kind: 'already-restarting' }
        await ui.inform(restartResultMessage(result, deps.isMac))

        return result
      }

      requesting = true

      try {
        const result = await run(ui)
        const message = withRecordLocation(restartResultMessage(result, deps.isMac), result, deps.recordLocation)

        if (message) {
          await ui.inform(message)
        }

        // main.ts sends this result back over IPC to the window that asked. The chat titles came from every window and
        // profile, so they stay in the dialog above and do not travel back with it.
        return withoutInterrupted(result)
      } finally {
        requesting = false
      }
    }
  }
}
