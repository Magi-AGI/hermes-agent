// S3: the durable reopen cursor. "Reopen Saved Session Windows" opens windows
// one at a time through the reopen queue (reopen-queue.ts). The queue lives in
// memory, so a crash, quit or restart partway through used to lose which
// windows were still to come, and the "Retry remaining windows" action with it.
//
// The cursor is a small file holding only the WINDOW IDS the queue has not yet
// verified, plus how many times it was resumed. The saved layout
// (session-windows-state.json) stays the one source of what a window is: a
// resume looks each id up in the CURRENT layout, so a window forgotten, or
// removed from the layout, since the cursor was written is never reopened.
//
// Rules:
// - Nothing resumes on its own. A launch only reports pending work
//   (pendingReopenStatus); resuming needs the user's "Retry remaining windows".
// - A window counts as done only after it was verified, so an interruption
//   while one is opening keeps it on the cursor. Reopening it again is safe:
//   the window registry focuses an open window instead of duplicating it.
// - Every "Retry remaining windows" counts against one bound
//   (MAX_REOPEN_RESUMES): a retry of a live halted queue and a resume from the
//   saved cursor alike. Each is counted on disk before it runs, and a count
//   that cannot be saved opens nothing. A fresh "Reopen saved session windows"
//   starts over at zero.
// - It fails closed, as far as the disk allows: unreadable or corrupt cursor
//   data reopens nothing and says so; a save that cannot be written removes
//   the cursor; a run halts before opening a window whose progress cannot be
//   saved. Removal can fail too: then the file may be stale, and this session
//   refuses to resume from it. Across a relaunch such a stale file is only as
//   safe as the saved layout, which still filters out windows removed from it.
// - This restores WINDOWS only. It does not preserve delegated work, and it
//   does not resume agents or turns.

import type { ReopenStep } from './reopen-queue'

export const REOPEN_CURSOR_VERSION = 1
export const MAX_REOPEN_RESUMES = 3

export interface ReopenCursor {
  pending: string[]
  resumes: number
  version: typeof REOPEN_CURSOR_VERSION
}

export type ReopenCursorLoad = { cursor: null | ReopenCursor; ok: true } | { error: string; ok: false }

/** The cursor file. `read` returns null when the file does not exist and throws on any other failure. */
export interface ReopenCursorFiles {
  read: () => null | string
  remove: () => void
  write: (text: string) => void
}

export type SavedLayoutLoad<E> = { entries: E[] } | { error: string }

export function parseReopenCursor(text: string): ReopenCursor {
  const value: unknown = JSON.parse(text)

  if (!value || typeof value !== 'object' || Array.isArray(value)) {
    throw new Error('not an object')
  }

  const { pending, resumes, version } = value as Record<string, unknown>

  if (version !== REOPEN_CURSOR_VERSION) {
    throw new Error(`unsupported version ${String(version)}`)
  }

  if (!Array.isArray(pending) || !pending.every(id => typeof id === 'string' && id.length > 0)) {
    throw new Error('pending is not a list of window ids')
  }

  if (typeof resumes !== 'number' || !Number.isInteger(resumes) || resumes < 0) {
    throw new Error('resumes is not a count')
  }

  return { version: REOPEN_CURSOR_VERSION, pending: [...pending], resumes }
}

const errorText = (err: unknown) => (err instanceof Error ? err.message : String(err))

export function createReopenCursorStore(files: ReopenCursorFiles, log: (line: string) => void) {
  // The resume count the current run was started with; saved with every report.
  let resumes = 0
  // True once the file could be neither updated nor removed: what is on disk
  // may be stale (it may still list a window handled or forgotten since), so
  // this session refuses to resume from it. Cleared by the next write or
  // removal that succeeds.
  let stale = false
  // Counts begin() calls: a writer that began a run can tell that another run
  // has begun on the cursor since (createRestartReopenCursor).
  let generation = 0

  function remove(why: string): boolean {
    try {
      files.remove()
      stale = false

      return true
    } catch (err) {
      stale = true
      log(`[reopen-cursor] cannot remove the cursor (${why}); it may be stale: ${errorText(err)}`)

      return false
    }
  }

  /** True only when the file now holds exactly `pending` (or is gone, for none). */
  function write(pending: string[], count: number): boolean {
    if (pending.length === 0) {
      return remove('nothing left to reopen')
    }

    try {
      files.write(JSON.stringify({ version: REOPEN_CURSOR_VERSION, pending, resumes: count }))
      stale = false

      return true
    } catch (err) {
      // A stale cursor would reopen windows already handled: drop it instead.
      log(`[reopen-cursor] cannot save reopen progress, removing it: ${errorText(err)}`)
      remove('save failed')

      return false
    }
  }

  function load(): ReopenCursorLoad {
    let text: null | string

    try {
      text = files.read()
    } catch (err) {
      return { ok: false, error: `unreadable: ${errorText(err)}` }
    }

    if (text === null) {
      return { ok: true, cursor: null }
    }

    try {
      return { ok: true, cursor: parseReopenCursor(text) }
    } catch (err) {
      return { ok: false, error: `corrupt: ${errorText(err)}` }
    }
  }

  return {
    load,
    /** A fresh Reopen starts at 0; a resume from the cursor starts at its new count. */
    begin(count: number) {
      resumes = count
      generation += 1
    },
    /** Changes with every begin(): once it does, another run has begun on the cursor. */
    generation(): number {
      return generation
    },
    /** The count the current run was started with. */
    resumeCount(): number {
      return resumes
    },
    /** The file could be neither updated nor removed; see `stale`. */
    isStale(): boolean {
      return stale
    },
    /** The queue's progress report: what is still to be verified. False: not saved. */
    track(pendingWindowIds: string[]): boolean {
      return write(pendingWindowIds, resumes)
    },
    /** "Close and Forget": the window leaves the saved cursor too. */
    forget(windowId: string) {
      const loaded = load()

      if ('error' in loaded) {
        log(`[reopen-cursor] cannot forget ${windowId} on the cursor (${loaded.error}); a resume of it fails closed`)

        return
      }

      if (loaded.cursor && loaded.cursor.pending.includes(windowId)) {
        write(
          loaded.cursor.pending.filter(id => id !== windowId),
          loaded.cursor.resumes
        )
      }
    },
    discard(why: string): boolean {
      return remove(why)
    }
  }
}

export type ReopenCursorStore = ReturnType<typeof createReopenCursorStore>

export type ReopenResumePlan<E> =
  | { discard: boolean; kind: 'unreadable' }
  | { kind: 'layout-unreadable' }
  | { dropped: string[]; entries: E[]; kind: 'run'; resumes: number }
  | { dropped: string[]; kind: 'none' }
  | { kind: 'exhausted'; resumes: number }

export function planReopenResume<E extends { windowId: string }>(
  loaded: ReopenCursorLoad,
  layout: SavedLayoutLoad<E>,
  isForgotten: (windowId: string) => boolean,
  max = MAX_REOPEN_RESUMES
): ReopenResumePlan<E> {
  // A cursor that cannot be read can never be trusted again: discard it.
  if (!loaded.ok) {
    return { kind: 'unreadable', discard: true }
  }

  if (!loaded.cursor) {
    return { kind: 'none', dropped: [] }
  }

  if (loaded.cursor.resumes >= max) {
    return { kind: 'exhausted', resumes: loaded.cursor.resumes }
  }

  // The layout may be briefly unreadable (a locked file): keep the cursor.
  if ('error' in layout) {
    return { kind: 'layout-unreadable' }
  }

  const byId = new Map(layout.entries.map(entry => [entry.windowId, entry]))
  const entries: E[] = []
  const dropped: string[] = []

  for (const id of loaded.cursor.pending) {
    const entry = byId.get(id)

    if (entry && !isForgotten(id)) {
      entries.push(entry)
    } else {
      dropped.push(id)
    }
  }

  return entries.length > 0
    ? { kind: 'run', entries, resumes: loaded.cursor.resumes + 1, dropped }
    : { kind: 'none', dropped }
}

export type PendingReopenStatus =
  | { count: number; kind: 'pending' }
  | { kind: 'exhausted'; max: number }
  | { kind: 'layout-unreadable' }
  | { kind: 'unreadable' }
  | null

/** What a launch tells the user about unfinished reopen work. It never starts it. */
export function pendingReopenStatus<E extends { windowId: string }>(
  loaded: ReopenCursorLoad,
  layout: SavedLayoutLoad<E>,
  isForgotten: (windowId: string) => boolean,
  max = MAX_REOPEN_RESUMES
): PendingReopenStatus {
  const plan = planReopenResume(loaded, layout, isForgotten, max)

  switch (plan.kind) {
    case 'run':
      return { kind: 'pending', count: plan.entries.length }

    case 'exhausted':
      return { kind: 'exhausted', max }

    case 'unreadable':
      return { kind: 'unreadable' }

    case 'layout-unreadable':
      return { kind: 'layout-unreadable' }

    case 'none':
      return null
  }
}

/** The launch report. A corrupt or exhausted cursor is terminal: it is shown
 *  once and then removed, so it does not warn again on every launch. If the
 *  removal itself fails it is shown again next launch, never hidden. */
export function settleLaunchReopenStatus<E extends { windowId: string }>(
  store: ReopenCursorStore,
  layout: SavedLayoutLoad<E>,
  isForgotten: (windowId: string) => boolean,
  max = MAX_REOPEN_RESUMES
): PendingReopenStatus {
  const status = pendingReopenStatus(store.load(), layout, isForgotten, max)

  if (status?.kind === 'unreadable' || status?.kind === 'exhausted') {
    store.discard(`reported at launch: ${status.kind}`)
  }

  return status
}

export type ReopenResumeResult =
  | { error: string; max: number; ok: false; reason: 'exhausted' }
  | { error: string; ok: false; reason: 'layout-unreadable' | 'nothing' | 'persist-failed' | 'unreadable' }
  | { ok: true }

const PERSIST_FAILED: ReopenResumeResult = {
  ok: false,
  reason: 'persist-failed',
  error: 'reopen progress could not be saved; nothing was reopened'
}

/** "Retry remaining windows" on a live halted queue (same run). It shares the
 *  bound with resumes from the saved cursor, and is counted on disk first. */
export async function resumeHaltedQueue(deps: {
  max?: number
  queue: { haltedIds: string[]; isActive: boolean; resume: () => Promise<{ error?: string; ok: boolean }> }
  store: ReopenCursorStore
}): Promise<ReopenResumeResult> {
  const max = deps.max ?? MAX_REOPEN_RESUMES

  // A retry while a run is under way joins it; that is not a new attempt.
  if (deps.queue.isActive) {
    await deps.queue.resume()

    return { ok: true }
  }

  if (deps.store.isStale()) {
    return PERSIST_FAILED
  }

  const next = deps.store.resumeCount() + 1

  if (next > max) {
    deps.store.discard('retries exhausted')

    return { ok: false, reason: 'exhausted', max, error: `reopening was retried ${max} times; nothing was reopened` }
  }

  deps.store.begin(next)

  if (!deps.store.track(deps.queue.haltedIds)) {
    return PERSIST_FAILED
  }

  const result = await deps.queue.resume()

  return result.ok ? { ok: true } : { ok: false, reason: 'nothing', error: result.error ?? 'nothing to resume' }
}

/** "Retry remaining windows" with no live halted queue: resume from the saved cursor. */
export async function resumeFromCursor<E extends { windowId: string }>(deps: {
  isForgotten: (windowId: string) => boolean
  loadSaved: () => SavedLayoutLoad<E>
  log?: (line: string) => void
  max?: number
  reopen: (entries: E[]) => Promise<void>
  store: ReopenCursorStore
}): Promise<ReopenResumeResult> {
  const max = deps.max ?? MAX_REOPEN_RESUMES

  // The file may still list windows handled or forgotten since: never trust it.
  if (deps.store.isStale()) {
    return PERSIST_FAILED
  }

  const loaded = deps.store.load()
  const plan = planReopenResume(loaded, deps.loadSaved(), deps.isForgotten, max)

  if (plan.kind === 'layout-unreadable') {
    return {
      ok: false,
      reason: 'layout-unreadable',
      error: 'the saved windows could not be read; nothing was reopened and the remainder is kept'
    }
  }

  if (plan.kind === 'unreadable') {
    if ('error' in loaded) {
      deps.log?.(`[reopen-cursor] ${loaded.error}; nothing was reopened`)
    }

    if (plan.discard) {
      deps.store.discard('unreadable cursor')
    }

    return { ok: false, reason: 'unreadable', error: 'saved reopen progress could not be read; nothing was reopened' }
  }

  if (plan.kind === 'exhausted') {
    deps.store.discard('retries exhausted')

    return { ok: false, reason: 'exhausted', max, error: `reopening was retried ${max} times; nothing was reopened` }
  }

  if (plan.kind === 'none') {
    if (plan.dropped.length > 0) {
      deps.store.discard('no saved window left on the cursor')
    }

    return { ok: false, reason: 'nothing', error: 'nothing to resume' }
  }

  // Counted on disk before anything opens, so a resume that dies mid-run still
  // uses up a retry. A count that cannot be saved opens nothing.
  deps.store.begin(plan.resumes)

  if (!deps.store.track(plan.entries.map(entry => entry.windowId))) {
    return PERSIST_FAILED
  }

  await deps.reopen(plan.entries)

  return { ok: true }
}

/** Q7 "Restart Backend" keeps its own reopen on the cursor too. The restart reopens every saved window itself, one
 *  at a time, and skips a window that fails and goes on (backend-restart-command.ts); it never runs the queue's
 *  halting loop. main.ts wires these into its restart deps:
 *  - read (readSavedWindows) notes which windows the restart will reopen. It writes nothing: the restart can still be
 *    cancelled, or fail to record, and then stops nothing. From then until finished(), isRunning is true: the restart
 *    is under way and reopens the saved windows itself, so main.ts turns a Reopen or a Retry away instead of running a
 *    second loop beside it (R-H2-3).
 *  - finished (requestBackendRestart, once the restart's result is shown or its request settles) ends that. It
 *    changes nothing on the cursor, and is safe to repeat or to call with no restart under way.
 *  - stopping (recycle, before the backend stops) drops a remainder an earlier Reopen left parked for Retry, since the
 *    restart reopens those windows itself, and saves every window read with a fresh retry count. The saved layout
 *    holds every window a remainder can, so the restart's list replaces any earlier cursor without losing a window.
 *    A restart that read no window (an unreadable layout reads as none) reopens none, and leaves both alone.
 *  - track (runEntry) lets a window leave the cursor only once it is verified. One that fails, is skipped or throws
 *    stays for Retry. The step reaches the restart unchanged.
 *  The restart writes only while the cursor is still its own. A reopen running when it stops keeps its cursor, and
 *  once a later restart, Reopen or Retry has begun a run, a step of this restart that settles late writes nothing. A
 *  save that fails never fails the restart: it is logged, and the store then holds no cursor rather than a wrong one. */
export function createRestartReopenCursor(deps: {
  isForgotten: (windowId: string) => boolean
  log: (line: string) => void
  queue: { clearHalted: () => void; readonly isActive: boolean }
  store: ReopenCursorStore
}) {
  // The window ids the restart read, in order.
  let read: string[] = []
  // This restart's windows not yet verified, while the cursor is its own.
  let run: null | { generation: number; remaining: string[] } = null
  // From read() until finished(): a restart is under way that reopens the saved windows itself.
  let running = false

  // Bookkeeping never throws into the restart: a log that fails is dropped.
  const say = (line: string) => {
    try {
      deps.log(`[backend-restart] ${line}`)
    } catch {
      // Nothing left to tell it to.
    }
  }

  const unsaved = (why?: unknown) =>
    say(
      `reopen progress could not be saved; the restart goes on without it${why === undefined ? '' : `: ${errorText(why)}`}`
    )

  function save(current: { remaining: string[] }) {
    current.remaining = current.remaining.filter(id => !deps.isForgotten(id))

    if (!deps.store.track(current.remaining)) {
      unsaved()
    }
  }

  return {
    read<W extends { windowId: string }>(windows: W[]): W[] {
      read = windows.map(entry => entry.windowId)
      running = true

      return windows
    },
    stopping() {
      run = null

      try {
        if (deps.queue.isActive) {
          say('a reopen is running; its progress stays on the reopen cursor')

          return
        }

        if (read.length === 0) {
          return
        }

        const remaining = read.filter(id => !deps.isForgotten(id))

        deps.queue.clearHalted()
        deps.store.begin(0)
        run = { generation: deps.store.generation(), remaining }
        save(run)
      } catch (err) {
        run = null
        unsaved(err)
      }
    },
    track(windowId: string, step: Promise<ReopenStep>): Promise<ReopenStep> {
      const current = run

      return step.then(result => {
        try {
          const ownCursor = current !== null && current === run && current.generation === deps.store.generation()

          if (ownCursor && result !== 'skipped' && result.ok) {
            current.remaining = current.remaining.filter(id => id !== windowId)
            save(current)
          }
        } catch (err) {
          unsaved(err)
        }

        return result
      })
    },
    finished() {
      running = false
    },
    get isRunning(): boolean {
      return running
    }
  }
}
