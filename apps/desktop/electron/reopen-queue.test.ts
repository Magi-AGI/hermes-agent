import assert from 'node:assert/strict'

import { test } from 'vitest'

import {
  createReopenQueue,
  failedReopenStep,
  type ReopenHalt,
  type ReopenHaltedPayload,
  reopenHaltedPayload,
  type ReopenStep
} from './reopen-queue'

const e = (windowId: string) => ({ windowId })

// A queue whose runEntry blocks until the test releases that window, so the
// test can observe how many windows are being opened at the same moment.
function harness(verdicts: Record<string, ReopenStep> = {}, progress?: string[][]) {
  const forgotten = new Set<string>()
  const opening = new Set<string>()
  const log: string[] = []
  const halts: ReopenHalt[] = []
  const waiters = new Map<string, () => void>()
  let maxConcurrent = 0

  const queue = createReopenQueue<{ windowId: string }>({
    runEntry: async entry => {
      opening.add(entry.windowId)
      maxConcurrent = Math.max(maxConcurrent, opening.size)
      log.push(entry.windowId)
      await new Promise<void>(resolve => waiters.set(entry.windowId, resolve))
      opening.delete(entry.windowId)

      // A failure verdict applies once: the retried window then comes up.
      const verdict = verdicts[entry.windowId] ?? { ok: true }

      delete verdicts[entry.windowId]

      return verdict
    },
    onHalt: halt => halts.push(halt),
    isForgotten: id => forgotten.has(id),
    ...(progress ? { onProgress: (ids: string[]) => void progress.push([...ids]) } : {})
  })

  const tick = () => new Promise(resolve => setTimeout(resolve, 0))

  return {
    queue,
    forgotten,
    log,
    halts,
    maxConcurrent: () => maxConcurrent,
    // Releases whichever window is currently opening; waits for the next to start.
    async release(windowId: string) {
      await tick()
      const resolve = waiters.get(windowId)

      assert.ok(resolve, `${windowId} is not opening (log: ${log.join(',')})`)
      waiters.delete(windowId)
      resolve()
      await tick()
    }
  }
}

test('Reopen and Resume never open windows in parallel: a Reopen during a Resume merges into it', async () => {
  const h = harness({ b: { ok: false, profile: 'p', reason: 'unready' } })

  // First run halts at b, leaving [b, c] for Resume.
  const first = h.queue.reopen([e('a'), e('b'), e('c')])

  await h.release('a')
  await h.release('b')
  await first
  assert.deepEqual(h.queue.haltedIds, ['b', 'c'])

  // Resume starts; a Reopen issued while it runs must merge into it, not open
  // a second queue's windows alongside it.
  const resume = h.queue.resume()
  const reopen = h.queue.reopen([e('c'), e('x')])

  await h.release('b')
  await h.release('c')
  await h.release('x')
  await Promise.all([reopen, resume])

  assert.equal(h.maxConcurrent(), 1)
  assert.deepEqual(h.log, ['a', 'b', 'b', 'c', 'x'])
})

test('Resume while a resumed queue runs joins it (one run)', async () => {
  const h = harness({ a: { ok: false, profile: null, reason: 'unready' } })

  const first = h.queue.reopen([e('a'), e('b')])

  await h.release('a')
  await first

  h.log.length = 0
  const r1 = h.queue.resume()
  const r2 = h.queue.resume()

  await h.release('a')
  await h.release('b')
  assert.deepEqual(await r1, { ok: true })
  assert.deepEqual(await r2, { ok: true })
  assert.equal(h.maxConcurrent(), 1)
  assert.deepEqual(h.log, ['a', 'b'])
})

test('a Reopen during an active queue merges new windows into it (no duplicates)', async () => {
  const h = harness()

  const first = h.queue.reopen([e('a'), e('b')])
  const second = h.queue.reopen([e('b'), e('c')])

  await h.release('a')
  await h.release('b')
  await h.release('c')
  await Promise.all([first, second])

  assert.equal(h.maxConcurrent(), 1)
  assert.deepEqual(h.log, ['a', 'b', 'c'])
})

test('a Reopen never re-admits a window the active queue is checking or already opened (Codex A4 r4 #3)', async () => {
  const h = harness()

  const first = h.queue.reopen([e('a'), e('b')])

  // a is being checked: a Reopen of [a, b, c] must add only c.
  const second = h.queue.reopen([e('a'), e('b'), e('c')])

  await h.release('a')
  await h.release('b')

  // b is done now too: re-admitting it would reopen it again.
  const third = h.queue.reopen([e('b'), e('c')])

  await h.release('c')
  await Promise.all([first, second, third])

  assert.deepEqual(h.log, ['a', 'b', 'c'])
})

test('a halt keeps the failed window and everything after it for Resume', async () => {
  const h = harness({ b: { ok: false, profile: 'p', reason: 'timeout' } })

  const run = h.queue.reopen([e('a'), e('b'), e('c')])

  await h.release('a')
  await h.release('b')
  await run

  assert.deepEqual(h.queue.haltedIds, ['b', 'c'])
  assert.deepEqual(h.halts, [{ restoredCount: 1, totalCount: 3, profile: 'p', reason: 'timeout' }])
})

test('Resume with nothing halted reports it', async () => {
  const h = harness()

  assert.deepEqual(await h.queue.resume(), { ok: false, error: 'nothing to resume' })
})

test('a fresh Reopen discards a halted queue', async () => {
  const h = harness({ a: { ok: false, profile: null, reason: 'unready' } })

  const first = h.queue.reopen([e('a')])

  await h.release('a')
  await first
  assert.deepEqual(h.queue.haltedIds, ['a'])

  const second = h.queue.reopen([e('z')])

  assert.deepEqual(h.queue.haltedIds, [])
  await h.release('z')
  await second
})

// ─── Codex A4 round 3 #2: Forget invalidates captured entries ────────────────

test('a window forgotten while an active queue runs is never opened', async () => {
  const h = harness()

  const run = h.queue.reopen([e('a'), e('b'), e('c')])

  // a is opening; the user forgets b (its entry was already captured).
  h.forgotten.add('b')
  h.queue.forget('b')
  await h.release('a')
  await h.release('c')
  await run

  assert.deepEqual(h.log, ['a', 'c'])
})

test('each entry re-checks Forget immediately before opening', async () => {
  const h = harness()

  const run = h.queue.reopen([e('a'), e('b')])

  // Only the forgotten predicate changes (no queue.forget call): the captured
  // entry must still not be opened.
  h.forgotten.add('b')
  await h.release('a')
  await run

  assert.deepEqual(h.log, ['a'])
})

test('a window forgotten from a halted queue is not reopened by Resume', async () => {
  const h = harness({ b: { ok: false, profile: null, reason: 'unready' } })

  const first = h.queue.reopen([e('a'), e('b'), e('c')])

  await h.release('a')
  await h.release('b')
  await first

  h.forgotten.add('c')
  h.queue.forget('c')
  assert.deepEqual(h.queue.haltedIds, ['b'])

  const resume = h.queue.resume()

  await h.release('b')
  await resume
  assert.deepEqual(h.log, ['a', 'b', 'b'])
})

test('forgetting the window being verified does not halt the queue on it', async () => {
  const h = harness({ a: { ok: false, profile: null, reason: 'window closed' } })

  const run = h.queue.reopen([e('a'), e('b')])

  h.forgotten.add('a')
  h.queue.forget('a')
  await h.release('a')
  await h.release('b')
  await run

  assert.deepEqual(h.halts, [])
  assert.deepEqual(h.log, ['a', 'b'])
})

test('a Reopen never enqueues a forgotten window', async () => {
  const h = harness()

  h.forgotten.add('a')

  const run = h.queue.reopen([e('a'), e('b')])

  await h.release('b')
  await run
  assert.deepEqual(h.log, ['b'])
})

// ─── S3: progress reports feed the durable reopen cursor ─────────────────────

test('progress counts the window being opened as remaining until it is verified', async () => {
  const progress: string[][] = []
  const h = harness({}, progress)

  const run = h.queue.reopen([e('a'), e('b')])

  // a is opening: a crash now must leave a on the cursor.
  await new Promise(resolve => setTimeout(resolve, 0))
  assert.deepEqual(progress.at(-1), ['a', 'b'])
  await h.release('a')
  assert.deepEqual(progress.at(-1), ['b'])
  await h.release('b')
  await run
  assert.deepEqual(progress.at(-1), [], 'a finished queue reports nothing remaining')
})

test('a halt reports the failed window and everything after it as remaining', async () => {
  const progress: string[][] = []
  const h = harness({ b: { ok: false, profile: 'p', reason: 'unready' } }, progress)

  const run = h.queue.reopen([e('a'), e('b'), e('c')])

  await h.release('a')
  await h.release('b')
  await run
  assert.deepEqual(progress.at(-1), ['b', 'c'])
})

test('forgetting a window removes it from the reported remainder of a running or halted queue', async () => {
  const progress: string[][] = []
  const h = harness({ b: { ok: false, profile: null, reason: 'unready' } }, progress)

  const run = h.queue.reopen([e('a'), e('b'), e('c')])

  await h.release('a')
  await h.release('b')
  await run
  h.forgotten.add('c')
  h.queue.forget('c')
  assert.deepEqual(progress.at(-1), ['b'])
})

test('forgetting a window on an idle queue reports nothing, so it never clears a saved cursor', async () => {
  const progress: string[][] = []
  const h = harness({}, progress)

  h.queue.forget('a')
  assert.deepEqual(progress, [])
})

// ─── Review fix: progress that cannot be saved stops the run (fail closed) ──

test('a window is not opened when its progress cannot be saved: the run halts, visibly, with nothing opened', async () => {
  const opened: string[] = []
  const halts: ReopenHalt[] = []
  let saves = 0

  const queue = createReopenQueue<{ windowId: string }>({
    runEntry: async entry => {
      opened.push(entry.windowId)

      return { ok: true }
    },
    onHalt: halt => halts.push(halt),
    // a's save works; the save before opening b fails.
    onProgress: () => {
      saves += 1

      return saves <= 3
    }
  })

  await queue.reopen([e('a'), e('b'), e('c')])

  assert.deepEqual(opened, ['a'])
  assert.deepEqual(queue.haltedIds, ['b', 'c'])
  assert.deepEqual(halts, [{ restoredCount: 1, totalCount: 3, profile: null, reason: 'reopen progress could not be saved', kind: 'persist' }])
})

// ─── S3 criterion 2.6: one slow window on a healthy backend is skipped ───────

const slowOnHealthy: ReopenStep = { ok: false, profile: 'p', reason: 'timed out', skip: true }

test('a window that times out on a healthy backend is skipped, the rest still open, and it is kept for Retry', async () => {
  const progress: string[][] = []
  const h = harness({ b: { ...slowOnHealthy } }, progress)

  const run = h.queue.reopen([e('a'), e('b'), e('c')])

  await h.release('a')
  await h.release('b')
  // c still opens; b, skipped, stays on the saved remainder meanwhile.
  assert.deepEqual(progress.at(-1), ['c', 'b'])
  await h.release('c')
  await run

  assert.deepEqual(h.log, ['a', 'b', 'c'])
  assert.deepEqual(h.queue.haltedIds, ['b'])
  assert.deepEqual(progress.at(-1), ['b'])
  assert.deepEqual(h.halts, [{ restoredCount: 2, totalCount: 3, profile: null, reason: 'timed out', kind: 'skipped' }])
})

test('a window failure that is not a healthy-backend timeout still halts the whole remainder', async () => {
  const h = harness({ b: { ok: false, profile: 'p', reason: 'backend health check failed' } })

  const run = h.queue.reopen([e('a'), e('b'), e('c')])

  await h.release('a')
  await h.release('b')
  await run

  assert.deepEqual(h.log, ['a', 'b'])
  assert.deepEqual(h.queue.haltedIds, ['b', 'c'])
})

test('a backend halt after a skip keeps the skipped window too', async () => {
  const h = harness({ a: { ...slowOnHealthy }, b: { ok: false, profile: 'p', reason: 'backend down' } })

  const run = h.queue.reopen([e('a'), e('b'), e('c')])

  await h.release('a')
  await h.release('b')
  await run

  assert.deepEqual(h.queue.haltedIds, ['b', 'c', 'a'])
  assert.equal(h.halts.length, 1)
  assert.equal(h.halts[0]?.kind, undefined)
})

// ─── S3 review B2 (Codex + AGY): a halt's notice is only as good as its save ─

const unsaved: ReopenHalt = {
  restoredCount: 0,
  totalCount: 0,
  profile: null,
  reason: 'reopen progress could not be saved',
  kind: 'persist'
}

// A queue whose saves start failing once `failFrom` has been opened, as a full
// or locked disk makes reopenCursor.track fail (main.ts onProgress).
function failingSaves(verdicts: Record<string, ReopenStep>, failFrom: string) {
  const opened: string[] = []
  const halts: ReopenHalt[] = []
  let failing = false

  const queue = createReopenQueue<{ windowId: string }>({
    runEntry: async entry => {
      opened.push(entry.windowId)
      failing ||= entry.windowId === failFrom

      return verdicts[entry.windowId] ?? { ok: true }
    },
    onHalt: halt => halts.push(halt),
    onProgress: () => !failing
  })

  return { queue, opened, halts }
}

test('B2: the last window skipped while its save fails halts as unsaved progress, not as "kept for Retry"', async () => {
  const s = failingSaves({ b: { ...slowOnHealthy } }, 'b')

  await s.queue.reopen([e('a'), e('b')])

  assert.deepEqual(s.opened, ['a', 'b'])
  assert.deepEqual(s.queue.haltedIds, ['b'], 'still kept in memory for a same-session retry')
  assert.deepEqual(s.halts, [{ ...unsaved, restoredCount: 1, totalCount: 2 }])
})

test('B2: a backend halt whose remainder cannot be saved halts as unsaved progress', async () => {
  const s = failingSaves({ b: { ok: false, profile: 'p', reason: 'backend down' } }, 'b')

  await s.queue.reopen([e('a'), e('b'), e('c')])

  assert.deepEqual(s.opened, ['a', 'b'])
  assert.deepEqual(s.queue.haltedIds, ['b', 'c'])
  assert.deepEqual(s.halts, [{ ...unsaved, restoredCount: 1, totalCount: 3 }])
})

test('B2: a skip whose place on the saved remainder cannot be recorded ends the run there, before the next window opens', async () => {
  const opened: string[] = []
  const halts: ReopenHalt[] = []
  let failNextSave = false

  const queue = createReopenQueue<{ windowId: string }>({
    runEntry: async entry => {
      opened.push(entry.windowId)

      if (entry.windowId === 'a') {
        // Only the save recording a's skip fails; every later save would work.
        failNextSave = true

        return { ...slowOnHealthy }
      }

      return { ok: true }
    },
    onHalt: halt => halts.push(halt),
    onProgress: () => {
      const saved = !failNextSave

      failNextSave = false

      return saved
    }
  })

  await queue.reopen([e('a'), e('b')])

  assert.deepEqual(opened, ['a'], 'fail closed: no window opens after an unsaved skip')
  assert.deepEqual(queue.haltedIds, ['b', 'a'])
  assert.deepEqual(halts, [{ ...unsaved, restoredCount: 0, totalCount: 2 }])
})

// ─── S3 review B5 (AGY): a forgotten skipped window takes its reason along ───

test('B5: once every skipped window is forgotten, a later skip reports its own reason', async () => {
  const h = harness({
    a: { ok: false, profile: 'p', reason: 'reason of a', skip: true },
    c: { ok: false, profile: 'p', reason: 'reason of c', skip: true }
  })

  const run = h.queue.reopen([e('a'), e('b'), e('c')])

  await h.release('a')
  h.forgotten.add('a')
  h.queue.forget('a')
  await h.release('b')
  await h.release('c')
  await run

  assert.deepEqual(h.queue.haltedIds, ['c'])
  assert.deepEqual(h.halts, [{ restoredCount: 1, totalCount: 2, profile: null, reason: 'reason of c', kind: 'skipped' }])
})

// ─── S3 review B8 (AGY): coverage the 2.6 batch did not add ──────────────────

test('B8 forget: a skipped window forgotten before the run ends is neither kept nor reported, and nothing halts', async () => {
  const progress: string[][] = []
  const h = harness({ b: { ...slowOnHealthy } }, progress)

  const run = h.queue.reopen([e('a'), e('b'), e('c')])

  await h.release('a')
  await h.release('b')
  assert.deepEqual(progress.at(-1), ['c', 'b'])
  h.forgotten.add('b')
  h.queue.forget('b')
  assert.deepEqual(progress.at(-1), ['c'], 'the forgotten window leaves the saved remainder at once')
  await h.release('c')
  await run

  assert.deepEqual(h.halts, [], 'nothing is left for Retry, so there is no halt notice')
  assert.deepEqual(h.queue.haltedIds, [])
  assert.deepEqual(progress.at(-1), [])
})

// main.ts runReopenEntry maps a failed gate result through failedReopenStep.
test('B8 skip predicate: of every timedOut x backendHealthy combination, only both strictly true sets the window aside', () => {
  const values = [true, false, undefined]

  for (const timedOut of values) {
    for (const backendHealthy of values) {
      const step = failedReopenStep('p', { reason: 'r', timedOut, backendHealthy })
      const label = JSON.stringify({ timedOut, backendHealthy })

      if (timedOut === true && backendHealthy === true) {
        assert.deepEqual(step, { ok: false, profile: 'p', reason: 'r', skip: true }, label)
      } else {
        assert.deepEqual(step, { ok: false, profile: 'p', reason: 'r' }, label)
        assert.equal('skip' in step, false, label)
      }
    }
  }
})

test('B8 skip predicate: through the queue, only a timeout on a confirmed-healthy backend lets the next window open', async () => {
  const cases = [
    [{ timedOut: true, backendHealthy: true }, true],
    [{ timedOut: true, backendHealthy: false }, false],
    [{ backendHealthy: true }, false],
    [{}, false]
  ] as const

  for (const [failure, continues] of cases) {
    const h = harness({ a: failedReopenStep('p', { reason: 'r', ...failure }) })
    const run = h.queue.reopen([e('a'), e('b')])

    await h.release('a')

    if (continues) {
      await h.release('b')
    }

    await run

    assert.deepEqual(h.log, continues ? ['a', 'b'] : ['a'], JSON.stringify(failure))
    assert.deepEqual(h.queue.haltedIds, continues ? ['a'] : ['a', 'b'], JSON.stringify(failure))
    assert.equal(h.halts[0]?.kind, continues ? 'skipped' : undefined, JSON.stringify(failure))
  }
})

// ─── S3 review B4 (AGY): the halt payload sent to the renderer keeps `kind` ──

test('B4: the reopen-halted payload keeps kind for persist and skipped halts and has every key for a plain halt', () => {
  for (const kind of ['persist', 'skipped'] as const) {
    assert.equal(reopenHaltedPayload({ restoredCount: 1, totalCount: 2, profile: null, reason: 'r', kind }).kind, kind)
  }

  const plain = reopenHaltedPayload({ restoredCount: 1, totalCount: 2, profile: 'p', reason: 'r' })

  assert.deepEqual(Object.keys(plain).sort(), ['kind', 'profile', 'reason', 'restoredCount', 'totalCount'])
  assert.equal(plain.kind, undefined)

  // Type-level, checked by `npm run typecheck` (tsconfig.electron.json): a
  // payload rebuilt field by field without `kind` does not compile.
  // @ts-expect-error -- `kind` is a required key of the payload (B4)
  const stripped: ReopenHaltedPayload = { restoredCount: 1, totalCount: 2, profile: null, reason: 'r' }

  assert.equal('kind' in stripped, false)
})

// ─── Batch H, H1: Restart Backend drops a remainder parked for Retry (main.ts restartReopenCursor) ──

test('H1: clearHalted drops a halted remainder without reporting it, so a later Retry walks none of it', async () => {
  const progress: string[][] = []
  const h = harness({ b: { ok: false, profile: 'p', reason: 'unready' } }, progress)
  const run = h.queue.reopen([e('a'), e('b'), e('c')])

  await h.release('a')
  await h.release('b')
  await run
  assert.deepEqual(h.queue.haltedIds, ['b', 'c'])

  const reports = progress.length

  h.queue.clearHalted()

  assert.deepEqual(h.queue.haltedIds, [])
  assert.equal(progress.length, reports, 'nothing is reported: the saved cursor is for the caller to replace')
  assert.deepEqual(await h.queue.resume(), { ok: false, error: 'nothing to resume' })
  assert.deepEqual(h.log, ['a', 'b'], 'the Retry opened nothing')
})

test('H1: clearHalted leaves a running queue alone: a Reopen merged in afterwards re-admits nothing, and the halt keeps its counts and remainder', async () => {
  const h = harness({ b: { ok: false, profile: 'p', reason: 'unready' } })
  const run = h.queue.reopen([e('a'), e('b'), e('c')])

  await h.release('a')
  h.queue.clearHalted()

  const merged = h.queue.reopen([e('a'), e('b'), e('c')])

  await h.release('b')
  await Promise.all([run, merged])

  assert.deepEqual(h.log, ['a', 'b'])
  assert.deepEqual(h.queue.haltedIds, ['b', 'c'])
  assert.deepEqual(h.halts, [{ restoredCount: 1, totalCount: 3, profile: 'p', reason: 'unready' }])
})
