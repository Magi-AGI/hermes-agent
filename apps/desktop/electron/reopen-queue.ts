// The ONE queue behind "Reopen Saved Session Windows" and "Retry remaining
// windows" (Codex A4 round 3 #3). Both commands used to have their own
// single-flight guard, so a Reopen and a Resume could each admit an unready
// window at the same time. Now there is exactly one active queue: a Reopen
// while it runs MERGES its entries into it (by window id), a Resume while it
// runs JOINS it, and neither ever runs a second queue in parallel.
//
// Windows are opened strictly one at a time (runEntry resolves once the window
// is verified ready, or reports why not). A failed window halts the queue; the
// failed entry and everything after it are kept for Resume. The one exception
// (S3 criterion 2.6): a window that only timed out while the backend was
// confirmed healthy is at fault itself, so it is set aside and the rest still
// open; the run then halts with the set-aside windows kept for Resume.

export type ReopenStep =
  | { ok: true }
  // `skip`: the window timed out on a backend the health probe had confirmed.
  // Every other failure, including a timeout with backend health unknown, halts.
  | { ok: false; profile: null | string; reason: string; skip?: boolean }
  | 'skipped'

export interface ReopenHalt {
  /** 'persist': the remainder could not be saved, so a Retry may find nothing to resume. It wins over
   *  any other cause of the halt (S3 review B2): no halt claims a remainder kept that was not saved.
   *  'skipped': every other window opened; only windows that timed out on a healthy backend are left. */
  kind?: 'persist' | 'skipped'
  profile: null | string
  reason: string
  restoredCount: number
  totalCount: number
}

/** The `hermes:window:reopen-halted` payload (main.ts notifyReopenHalted, then the renderer's halt
 *  notice). Every ReopenHalt key is REQUIRED here, `kind` included (undefined for a plain halt), so a
 *  payload rebuilt or sanitized field by field cannot drop `kind`, which picks the 'persist' /
 *  'skipped' copy, without a type error (S3 review B4). */
export type ReopenHaltedPayload = { [K in keyof Required<ReopenHalt>]: ReopenHalt[K] }

export function reopenHaltedPayload(halt: ReopenHalt): ReopenHaltedPayload {
  return {
    kind: halt.kind,
    profile: halt.profile,
    reason: halt.reason,
    restoredCount: halt.restoredCount,
    totalCount: halt.totalCount
  }
}

/** The queue step for a window that failed its readiness gate (main.ts runReopenEntry). Criterion
 *  2.6: only a timeout on a backend the probe had CONFIRMED healthy, both strictly true, sets the
 *  window aside; every other failure, a timeout with backend health unknown included, halts. */
export function failedReopenStep(
  profile: null | string,
  failure: { backendHealthy?: boolean; reason?: string; timedOut?: boolean }
): Extract<ReopenStep, { ok: false }> {
  const skip = failure.timedOut === true && failure.backendHealthy === true

  return { ok: false, profile, reason: failure.reason, ...(skip ? { skip: true } : {}) }
}

export function createReopenQueue<E extends { windowId: string }>(deps: {
  runEntry: (entry: E) => Promise<ReopenStep>
  onHalt: (halt: ReopenHalt) => void
  settle?: () => Promise<void>
  /** "Close and Forget This Window" (Codex A4 round 3 #2): never (re)opened. */
  isForgotten?: (windowId: string) => boolean
  /** S3: every window not yet verified, in order: the one being opened, the
   *  rest of the run, or a halted remainder. Empty once nothing is left. The
   *  durable reopen cursor saves this, so a window counts as done only after
   *  it was verified, never merely because it was started. Returning false
   *  means the remainder could not be saved: no further window is opened. */
  onProgress?: (remainingWindowIds: string[]) => boolean | void
}) {
  const cancelled = (windowId: string) => deps.isForgotten?.(windowId) === true
  let pending: E[] = []
  let current: E | null = null
  let halted: E[] | null = null
  let active: Promise<void> | null = null
  // Windows set aside this run (criterion 2.6), still unrestored: they stay on
  // the saved remainder, after the windows still to come.
  let deferred: E[] = []
  let deferredReason: null | string = null

  function report(): boolean {
    const remaining = halted ?? [...(current ? [current] : []), ...pending, ...deferred]

    return deps.onProgress?.(remaining.map(entry => entry.windowId)) !== false
  }

  let restored = 0
  let total = 0

  const unsavedHalt = (): ReopenHalt => ({
    restoredCount: restored,
    totalCount: total,
    profile: null,
    reason: 'reopen progress could not be saved',
    kind: 'persist'
  })

  // Ends the run with `kept` as the halted remainder, for an explicit Retry.
  // The notice is only as good as the save (S3 review B2, Codex + AGY): a
  // remainder that could not be saved halts as 'persist', whatever stopped the
  // run, never as a halt that says the windows are kept for Retry.
  function halt(kept: E[], notice: ReopenHalt) {
    halted = kept
    pending = []
    deferred = []
    deps.onHalt(report() ? notice : unsavedHalt())
  }

  // Every window id admitted during the current run — pending, being checked
  // or already done (Codex A4 round 4 #3): a Reopen merged in mid-run never
  // opens one of them a second time.
  let admitted = new Set<string>()

  function enqueue(entries: E[]) {
    for (const entry of entries) {
      if (!admitted.has(entry.windowId) && !cancelled(entry.windowId)) {
        admitted.add(entry.windowId)
        pending.push(entry)
        total += 1
      }
    }
  }

  async function drain() {
    while (pending.length > 0) {
      const entry = pending.shift() as E

      // Re-checked immediately before opening: the entry was captured earlier,
      // and its window may have been forgotten since (during a settle or while
      // an earlier window was being verified).
      if (cancelled(entry.windowId)) {
        total -= 1
        report()

        continue
      }

      current = entry

      // Fail closed: a window whose place in the remainder cannot be saved is
      // not opened. The run halts with it kept, as on any other halt.
      if (!report()) {
        current = null
        halt([entry, ...pending, ...deferred], unsavedHalt())

        return
      }

      const step = await deps.runEntry(entry)

      current = null

      // A window forgotten while it was being verified closed on purpose: that
      // is not a failure to halt on (nor an entry to keep for Resume).
      if (step !== 'skipped' && 'reason' in step && !cancelled(entry.windowId)) {
        // Criterion 2.6: a window that timed out on a confirmed-healthy backend
        // is set aside, not halted on; the windows after it still open.
        if (step.skip === true) {
          deferred.push(entry)
          deferredReason ??= step.reason

          // Fail closed, as before opening a window (S3 review B2): a set-aside
          // window whose place on the saved remainder was not recorded ends the
          // run here, before any further window opens.
          if (!report()) {
            halt([...pending, ...deferred], unsavedHalt())

            return
          }

          if (pending.length > 0) {
            await deps.settle?.()
          }

          continue
        }

        halt([entry, ...pending, ...deferred], {
          restoredCount: restored,
          totalCount: total,
          profile: step.profile,
          reason: step.reason
        })

        return
      }

      restored += 1
      report()

      if (pending.length > 0) {
        await deps.settle?.()
      }
    }

    // Every other window opened. The set-aside windows become the halted
    // remainder, for an explicit Resume: nothing retries them on its own.
    if (deferred.length > 0) {
      const kept = deferred.filter(entry => !cancelled(entry.windowId))

      total -= deferred.length - kept.length
      deferred = []

      if (kept.length > 0) {
        halt(kept, {
          restoredCount: restored,
          totalCount: total,
          profile: null,
          reason: deferredReason ?? 'not ready in time',
          kind: 'skipped'
        })
      } else {
        report()
      }
    }
  }

  function start(): Promise<void> {
    if (!active) {
      active = drain().finally(() => {
        active = null
      })
    }

    return active
  }

  function reset() {
    admitted = new Set()
    halted = null
    deferred = []
    deferredReason = null
    restored = 0
    total = 0
  }

  return {
    /** Reopen: a fresh queue from `entries`, or merged into the running one. */
    reopen(entries: E[]): Promise<void> {
      if (!active) {
        reset()
      }

      enqueue(entries)
      report()

      return start()
    },
    /** Resume a halted queue; joins the running one instead of starting a second. */
    async resume(): Promise<{ error?: string; ok: boolean }> {
      if (active) {
        await active

        return { ok: true }
      }

      if (!halted || halted.length === 0) {
        return { ok: false, error: 'nothing to resume' }
      }

      const entries = halted

      reset()
      enqueue(entries)
      report()
      await start()

      return { ok: true }
    },
    /** A forgotten window leaves the active AND the halted queue. */
    forget(windowId: string) {
      const before = pending.length + deferred.length

      pending = pending.filter(entry => entry.windowId !== windowId)
      deferred = deferred.filter(entry => entry.windowId !== windowId)
      total -= before - pending.length - deferred.length

      // With no set-aside window left, its reason goes too (S3 review B5): a
      // later skip in this run reports its own.
      if (deferred.length === 0) {
        deferredReason = null
      }

      if (halted) {
        halted = halted.filter(entry => entry.windowId !== windowId)
      }

      // Only a running or halted queue has a remainder to report. An idle one
      // reports nothing: an empty report would clear a cursor saved by an
      // earlier run, which only its own resume, or a fresh Reopen, may do.
      if (active || halted) {
        report()
      }
    },
    /** Restart Backend reopens every saved window itself (main.ts restartReopenCursor), so a remainder an
     *  earlier run left halted for Resume is dropped as it stops the backend: a later Retry does not walk
     *  those windows again. A running queue is left alone. Reports nothing: the saved cursor is the
     *  caller's to replace. */
    clearHalted() {
      if (!active) {
        reset()
      }
    },
    get isActive() {
      return active !== null
    },
    get haltedIds(): string[] {
      return (halted ?? []).map(entry => entry.windowId)
    }
  }
}
