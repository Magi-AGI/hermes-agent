import assert from 'node:assert/strict'

import { test } from 'vitest'

import {
  createReopenCursorStore,
  createRestartReopenCursor,
  MAX_REOPEN_RESUMES,
  pendingReopenStatus,
  planReopenResume,
  resumeFromCursor,
  resumeHaltedQueue,
  settleLaunchReopenStatus
} from './reopen-cursor'
import { createReopenQueue, type ReopenHalt, type ReopenStep } from './reopen-queue'

type Entry = { windowId: string; sessionId: string }

const saved = (...ids: string[]) => ({ entries: ids.map(id => ({ windowId: id, sessionId: `session-${id}` })) })

// A cursor file in memory: absent (null), present, or failing to read.
function fakeFs(initial: null | string = null) {
  const state = {
    text: initial as null | string,
    readError: null as Error | null,
    removeError: null as Error | null,
    writeError: null as Error | null
  }

  const logs: string[] = []

  const fs = {
    read: () => {
      if (state.readError) {
        throw state.readError
      }

      return state.text
    },
    write: (text: string) => {
      if (state.writeError) {
        throw state.writeError
      }

      state.text = text
    },
    remove: () => {
      if (state.removeError) {
        throw state.removeError
      }

      state.text = null
    }
  }

  return { fs, logs, log: (line: string) => logs.push(line), state }
}

const noneForgotten = () => false

// ─── The store ──────────────────────────────────────────────────────────────

test('the cursor saves what is left to reopen and reads it back', () => {
  const f = fakeFs()
  const store = createReopenCursorStore(f.fs, f.log)

  store.begin(0)
  store.track(['a', 'b'])

  assert.deepEqual(createReopenCursorStore(f.fs, f.log).load(), {
    ok: true,
    cursor: { version: 1, pending: ['a', 'b'], resumes: 0 }
  })
})

test('nothing left to reopen removes the cursor file', () => {
  const f = fakeFs()
  const store = createReopenCursorStore(f.fs, f.log)

  store.track(['a'])
  store.track([])
  assert.equal(f.state.text, null)
  assert.deepEqual(store.load(), { ok: true, cursor: null })
})

test('a failed write removes the cursor instead of leaving stale progress on disk (fail closed)', () => {
  const f = fakeFs()
  const store = createReopenCursorStore(f.fs, f.log)

  store.track(['a', 'b'])
  f.state.writeError = new Error('ENOSPC: no space left on device')
  store.track(['b'])

  assert.equal(f.state.text, null, 'the outdated cursor, which still lists a, must not survive')
  assert.ok(f.logs.some(line => line.includes('ENOSPC')), f.logs.join('\n'))
})

test('corrupt cursor data reads as an error, never as an empty cursor', () => {
  for (const text of ['{not json', '[]', '{"version":2,"pending":["a"],"resumes":0}', '{"version":1,"pending":[1],"resumes":0}', '{"version":1,"pending":["a"],"resumes":-1}', '{"version":1,"pending":["a"]}']) {
    const f = fakeFs(text)
    const loaded = createReopenCursorStore(f.fs, f.log).load()

    assert.equal(loaded.ok, false, text)
  }
})

test('an unreadable cursor file reads as an error', () => {
  const f = fakeFs('{"version":1,"pending":["a"],"resumes":0}')

  f.state.readError = Object.assign(new Error('EACCES: permission denied'), { code: 'EACCES' })
  assert.equal(createReopenCursorStore(f.fs, f.log).load().ok, false)
})

test('Close and Forget removes the window from the saved cursor, and removes the file when it was the last one', () => {
  const f = fakeFs('{"version":1,"pending":["a","b"],"resumes":1}')
  const store = createReopenCursorStore(f.fs, f.log)

  store.forget('a')
  assert.deepEqual(store.load(), { ok: true, cursor: { version: 1, pending: ['b'], resumes: 1 } })
  store.forget('b')
  assert.equal(f.state.text, null)
})

test('Close and Forget on an unreadable cursor leaves it alone and says so; resuming it fails closed anyway', () => {
  const f = fakeFs('{broken')
  const store = createReopenCursorStore(f.fs, f.log)

  store.forget('a')
  assert.equal(f.state.text, '{broken')
  assert.ok(f.logs.some(line => line.includes('forget')), f.logs.join('\n'))
})

// ─── Planning a resume from the cursor ──────────────────────────────────────

test('a resume resolves cursor ids against the CURRENT saved windows: stale and forgotten ids are dropped', () => {
  const plan = planReopenResume<Entry>(
    { ok: true, cursor: { version: 1, pending: ['gone', 'a', 'forgot', 'b'], resumes: 0 } },
    saved('a', 'b', 'forgot', 'c'),
    id => id === 'forgot'
  )

  assert.deepEqual(plan, {
    kind: 'run',
    entries: [
      { windowId: 'a', sessionId: 'session-a' },
      { windowId: 'b', sessionId: 'session-b' }
    ],
    resumes: 1,
    dropped: ['gone', 'forgot']
  })
})

test('a cursor whose every id is stale or forgotten has nothing to run', () => {
  const plan = planReopenResume<Entry>(
    { ok: true, cursor: { version: 1, pending: ['gone'], resumes: 0 } },
    saved('a'),
    noneForgotten
  )

  assert.deepEqual(plan, { kind: 'none', dropped: ['gone'] })
})

test('retries are bounded: a cursor already resumed the maximum number of times is exhausted', () => {
  const plan = planReopenResume<Entry>(
    { ok: true, cursor: { version: 1, pending: ['a'], resumes: MAX_REOPEN_RESUMES }, },
    saved('a'),
    noneForgotten
  )

  assert.deepEqual(plan, { kind: 'exhausted', resumes: MAX_REOPEN_RESUMES })
})

test('an unreadable cursor plans nothing and is discarded; an unreadable saved layout plans nothing and keeps the cursor', () => {
  assert.deepEqual(planReopenResume<Entry>({ ok: false, error: 'bad json' }, saved('a'), noneForgotten), {
    kind: 'unreadable',
    discard: true
  })
  assert.deepEqual(
    planReopenResume<Entry>(
      { ok: true, cursor: { version: 1, pending: ['a'], resumes: 0 } },
      { error: 'EBUSY' },
      noneForgotten
    ),
    { kind: 'layout-unreadable' }
  )
})

test('launch status reports pending work without starting it', () => {
  assert.deepEqual(
    pendingReopenStatus<Entry>({ ok: true, cursor: { version: 1, pending: ['a', 'b'], resumes: 0 } }, saved('a', 'b'), noneForgotten),
    { kind: 'pending', count: 2 }
  )
  assert.deepEqual(pendingReopenStatus<Entry>({ ok: false, error: 'x' }, saved('a'), noneForgotten), { kind: 'unreadable' })
  assert.deepEqual(
    pendingReopenStatus<Entry>({ ok: true, cursor: { version: 1, pending: ['a'], resumes: MAX_REOPEN_RESUMES } }, saved('a'), noneForgotten),
    { kind: 'exhausted', max: MAX_REOPEN_RESUMES }
  )
  assert.equal(pendingReopenStatus<Entry>({ ok: true, cursor: null }, saved('a'), noneForgotten), null)
})

// ─── Resuming, end to end through the real queue ────────────────────────────

function wired(f: ReturnType<typeof fakeFs>, layout: { entries: Entry[] } | { error: string }, opened: string[]) {
  const store = createReopenCursorStore(f.fs, f.log)

  const queue = createReopenQueue<Entry>({
    runEntry: async entry => {
      opened.push(entry.windowId)

      return { ok: true }
    },
    onHalt: () => undefined,
    onProgress: ids => store.track(ids)
  })

  const resume = () =>
    resumeFromCursor<Entry>({
      store,
      loadSaved: () => layout,
      isForgotten: noneForgotten,
      reopen: entries => queue.reopen(entries)
    })

  return { store, queue, resume }
}

test('interrupted mid-reopen: after a relaunch, an explicit resume opens only what was left, once, and clears the cursor', async () => {
  const f = fakeFs()
  const before: string[] = []
  let crash: () => void = () => undefined
  const store = createReopenCursorStore(f.fs, f.log)

  // First run: a opens; b starts opening and the app dies before b is verified.
  const queue = createReopenQueue<Entry>({
    runEntry: async entry => {
      before.push(entry.windowId)

      if (entry.windowId === 'b') {
        await new Promise<void>(resolve => {
          crash = resolve
        })
      }

      return { ok: true }
    },
    onHalt: () => undefined,
    onProgress: ids => store.track(ids)
  })

  store.begin(0)
  void queue.reopen(saved('a', 'b', 'c').entries)
  await new Promise(resolve => setTimeout(resolve, 0))
  assert.deepEqual(before, ['a', 'b'])

  // What survives on disk is what was not yet verified: b (mid-open) and c.
  const onDisk = f.state.text
  assert.deepEqual(JSON.parse(onDisk as string), { version: 1, pending: ['b', 'c'], resumes: 0 })
  crash()

  // Relaunch: a fresh process over the same file. Nothing reopens on its own.
  const relaunch = fakeFs(onDisk)
  const opened: string[] = []
  const w = wired(relaunch, saved('a', 'b', 'c'), opened)

  assert.deepEqual(opened, [])
  assert.deepEqual(await w.resume(), { ok: true })
  assert.deepEqual(opened, ['b', 'c'])
  assert.equal(relaunch.state.text, null, 'a finished resume leaves no pending work')
})

test('every resume from the cursor is counted before it runs, so a resume that dies mid-run still uses up a retry', async () => {
  const f = fakeFs('{"version":1,"pending":["a"],"resumes":1}')
  const store = createReopenCursorStore(f.fs, f.log)

  const queue = createReopenQueue<Entry>({
    runEntry: () => new Promise(() => undefined),
    onHalt: () => undefined,
    onProgress: ids => store.track(ids)
  })

  void resumeFromCursor<Entry>({
    store,
    loadSaved: () => saved('a'),
    isForgotten: noneForgotten,
    reopen: entries => queue.reopen(entries)
  })
  await new Promise(resolve => setTimeout(resolve, 0))

  assert.deepEqual(JSON.parse(f.state.text as string), { version: 1, pending: ['a'], resumes: 2 })
})

test('retry exhaustion fails closed with a reason, opens nothing and clears the cursor', async () => {
  const f = fakeFs(JSON.stringify({ version: 1, pending: ['a'], resumes: MAX_REOPEN_RESUMES }))
  const opened: string[] = []
  const w = wired(f, saved('a'), opened)

  const result = await w.resume()

  assert.equal(result.ok, false)
  assert.equal('reason' in result && result.reason, 'exhausted')
  assert.deepEqual(opened, [])
  assert.equal(f.state.text, null)
})

test('corrupt cursor data fails closed with a reason, opens nothing and is cleared', async () => {
  const f = fakeFs('{"version":1,"pending":')
  const opened: string[] = []
  const w = wired(f, saved('a'), opened)

  const result = await w.resume()

  assert.equal('reason' in result && result.reason, 'unreadable')
  assert.deepEqual(opened, [])
  assert.equal(f.state.text, null)
})

test('an unreadable saved layout fails closed and keeps the cursor for a later retry', async () => {
  const text = '{"version":1,"pending":["a"],"resumes":0}'
  const f = fakeFs(text)
  const opened: string[] = []
  const w = wired(f, { error: 'EBUSY' }, opened)

  const result = await w.resume()

  assert.equal('reason' in result && result.reason, 'layout-unreadable')
  assert.deepEqual(opened, [])
  assert.equal(f.state.text, text)
})

test('a cursor left only with forgotten or removed windows reopens nothing and is cleared', async () => {
  const f = fakeFs('{"version":1,"pending":["gone"],"resumes":0}')
  const opened: string[] = []
  const w = wired(f, saved('a'), opened)

  const result = await w.resume()

  assert.equal('reason' in result && result.reason, 'nothing')
  assert.deepEqual(opened, [])
  assert.equal(f.state.text, null)
})

test('an already-open window on the cursor is handed to the queue once, never duplicated', async () => {
  // The queue's runEntry goes through the window registry, which focuses an
  // open window instead of creating a second one; the cursor only has to hand
  // each id over once.
  const f = fakeFs('{"version":1,"pending":["open","b"],"resumes":0}')
  const opened: string[] = []
  const w = wired(f, saved('open', 'b'), opened)

  await w.resume()
  assert.deepEqual(opened, ['open', 'b'])
})

// ─── Review fixes (Codex/AGY r4-s3): persistence results, the bound, launch ──

const cursorText = (pending: string[], resumes = 0) => JSON.stringify({ version: 1, pending, resumes })

test('a resume opens nothing when its retry count cannot be saved first', async () => {
  const f = fakeFs(cursorText(['a']))
  const opened: string[] = []
  const w = wired(f, saved('a'), opened)

  f.state.writeError = new Error('ENOSPC: no space left on device')

  const result = await w.resume()

  assert.equal('reason' in result && result.reason, 'persist-failed')
  assert.deepEqual(opened, [])
})

test('a save that fails and whose removal also fails is reported, and this session will not resume that stale cursor', async () => {
  const f = fakeFs(cursorText(['a', 'b']))
  const opened: string[] = []
  const w = wired(f, saved('a', 'b'), opened)

  f.state.writeError = new Error('EPERM')
  f.state.removeError = new Error('EBUSY')
  assert.equal(w.store.track(['b']), false)
  assert.equal(f.state.text, cursorText(['a', 'b']), 'the file could not be changed at all')
  f.state.writeError = null
  f.state.removeError = null

  const result = await w.resume()

  assert.equal('reason' in result && result.reason, 'persist-failed')
  assert.deepEqual(opened, [])
})

test('Close and Forget that cannot reach the cursor file blocks resuming it, so the forgotten window is never reopened from it', async () => {
  const f = fakeFs(cursorText(['a', 'b']))
  const opened: string[] = []
  const w = wired(f, saved('a', 'b'), opened)

  f.state.writeError = new Error('EPERM')
  f.state.removeError = new Error('EBUSY')
  w.store.forget('a')
  f.state.writeError = null
  f.state.removeError = null

  const result = await w.resume()

  assert.equal('reason' in result && result.reason, 'persist-failed')
  assert.deepEqual(opened, [])
})

test('retries of a halted queue in the same run share the bound, each counted on disk before it runs', async () => {
  const f = fakeFs()
  const store = createReopenCursorStore(f.fs, f.log)
  const opened: string[] = []

  const queue = createReopenQueue<Entry>({
    runEntry: async entry => {
      opened.push(entry.windowId)

      return entry.windowId === 'b' ? { ok: false, profile: null, reason: 'unready' } : { ok: true }
    },
    onHalt: () => undefined,
    onProgress: ids => store.track(ids)
  })

  store.begin(0)
  await queue.reopen(saved('a', 'b').entries)
  assert.deepEqual(queue.haltedIds, ['b'])

  for (let retry = 1; retry <= MAX_REOPEN_RESUMES; retry += 1) {
    assert.deepEqual(await resumeHaltedQueue({ store, queue }), { ok: true })
    assert.equal(JSON.parse(f.state.text as string).resumes, retry)
  }

  opened.length = 0

  const refused = await resumeHaltedQueue({ store, queue })

  assert.equal('reason' in refused && refused.reason, 'exhausted')
  assert.deepEqual(opened, [], 'an exhausted retry opens nothing')
  assert.equal(f.state.text, null, 'and its cursor is cleared')
})

test('a same-run retry opens nothing when its count cannot be saved', async () => {
  const f = fakeFs()
  const store = createReopenCursorStore(f.fs, f.log)
  const opened: string[] = []

  const queue = createReopenQueue<Entry>({
    runEntry: async entry => {
      opened.push(entry.windowId)

      return { ok: false, profile: null, reason: 'unready' }
    },
    onHalt: () => undefined,
    onProgress: ids => store.track(ids)
  })

  await queue.reopen(saved('a').entries)
  opened.length = 0
  f.state.writeError = new Error('ENOSPC')

  const result = await resumeHaltedQueue({ store, queue })

  assert.equal('reason' in result && result.reason, 'persist-failed')
  assert.deepEqual(opened, [])
})

test('at launch a corrupt or exhausted cursor is reported once and then cleared; an unreadable layout keeps it', () => {
  const corrupt = fakeFs('{oops')
  const corruptStore = createReopenCursorStore(corrupt.fs, corrupt.log)

  assert.deepEqual(settleLaunchReopenStatus<Entry>(corruptStore, saved('a'), noneForgotten), { kind: 'unreadable' })
  assert.equal(corrupt.state.text, null)
  assert.equal(settleLaunchReopenStatus<Entry>(corruptStore, saved('a'), noneForgotten), null, 'not re-warned next launch')

  const spent = fakeFs(cursorText(['a'], MAX_REOPEN_RESUMES))
  const spentStore = createReopenCursorStore(spent.fs, spent.log)

  assert.deepEqual(settleLaunchReopenStatus<Entry>(spentStore, saved('a'), noneForgotten), {
    kind: 'exhausted',
    max: MAX_REOPEN_RESUMES
  })
  assert.equal(spent.state.text, null)

  const locked = fakeFs(cursorText(['a']))
  const lockedStore = createReopenCursorStore(locked.fs, locked.log)

  assert.deepEqual(settleLaunchReopenStatus<Entry>(lockedStore, { error: 'EBUSY' }, noneForgotten), { kind: 'layout-unreadable' })
  assert.equal(locked.state.text, cursorText(['a']))
})

test('at launch a corrupt cursor that cannot be removed is still reported, every launch, rather than hidden', () => {
  const f = fakeFs('{oops')
  const store = createReopenCursorStore(f.fs, f.log)

  f.state.removeError = new Error('EPERM')
  assert.deepEqual(settleLaunchReopenStatus<Entry>(store, saved('a'), noneForgotten), { kind: 'unreadable' })
  assert.deepEqual(settleLaunchReopenStatus<Entry>(store, saved('a'), noneForgotten), { kind: 'unreadable' })
})

// ─── S3 review B8 (AGY, Codex): a skip never uses up a retry ─────────────────

// b and c time out on a healthy backend every time they are opened (2.6).
function skippingRun(f: ReturnType<typeof fakeFs>) {
  const store = createReopenCursorStore(f.fs, f.log)
  const opened: string[] = []
  const halts: ReopenHalt[] = []

  const queue = createReopenQueue<Entry>({
    runEntry: async entry => {
      opened.push(entry.windowId)

      return entry.windowId === 'a' ? { ok: true } : { ok: false, profile: null, reason: 'timed out', skip: true }
    },
    onHalt: halt => halts.push(halt),
    onProgress: ids => store.track(ids)
  })

  return { store, queue, opened, halts }
}

test('B8 retry cap: a run that skips windows uses up no retry: the count on disk stays where it was', async () => {
  const f = fakeFs()
  const r = skippingRun(f)

  r.store.begin(0)
  await r.queue.reopen(saved('a', 'b', 'c').entries)

  assert.deepEqual(r.queue.haltedIds, ['b', 'c'])
  assert.equal(r.halts.at(-1)?.kind, 'skipped')
  assert.deepEqual(JSON.parse(f.state.text as string), { version: 1, pending: ['b', 'c'], resumes: 0 }, 'two skips, no retry used')
})

test('B8 retry cap: skip, then Retry x3, then exhausted: each Retry counts once however many windows it skips', async () => {
  const f = fakeFs()
  const r = skippingRun(f)

  r.store.begin(0)
  await r.queue.reopen(saved('a', 'b', 'c').entries)

  for (let retry = 1; retry <= MAX_REOPEN_RESUMES; retry += 1) {
    assert.deepEqual(await resumeHaltedQueue({ store: r.store, queue: r.queue }), { ok: true })
    assert.deepEqual(r.queue.haltedIds, ['b', 'c'], `retry ${retry} skipped both again`)
    assert.equal(r.halts.at(-1)?.kind, 'skipped')
    assert.equal(JSON.parse(f.state.text as string).resumes, retry, 'one retry per Retry, not one per skipped window')
  }

  r.opened.length = 0

  const refused = await resumeHaltedQueue({ store: r.store, queue: r.queue })

  assert.equal('reason' in refused && refused.reason, 'exhausted')
  assert.deepEqual(r.opened, [], 'the 4th Retry opens nothing')
  assert.equal(f.state.text, null, 'and its cursor is cleared')
})

// ─── Batch H, H1 + H2: Restart Backend's own reopen on the cursor (main.ts restartReopenCursor) ─────

const notReady: ReopenStep = { ok: false, profile: null, reason: 'not ready' }
const restartWindows = (...ids: string[]) => ids.map(windowId => ({ windowId }))
const onDisk = (f: ReturnType<typeof fakeFs>) => (f.state.text === null ? null : JSON.parse(f.state.text))

// The cursor store, the reopen queue and Restart Backend's tracker, wired as main.ts wires them. The queue's own
// opener fails each window named in `queueFails` the first time it opens it.
function restartRun(f: ReturnType<typeof fakeFs>, options: { forgotten?: Set<string>; queueFails?: string[] } = {}) {
  const store = createReopenCursorStore(f.fs, f.log)
  const forgotten = options.forgotten ?? new Set<string>()
  const failing = new Set(options.queueFails ?? [])

  const queue = createReopenQueue<Entry>({
    runEntry: async entry => (failing.delete(entry.windowId) ? notReady : { ok: true }),
    onHalt: () => undefined,
    isForgotten: id => forgotten.has(id),
    onProgress: ids => store.track(ids)
  })

  const cursor = createRestartReopenCursor({ store, queue, isForgotten: id => forgotten.has(id), log: f.log })

  return { store, queue, cursor }
}

test('H2: a restart saves every window it read on the cursor when it stops the backend, with a fresh retry count; reading alone writes nothing', () => {
  const f = fakeFs(cursorText(['x'], 2))
  const r = restartRun(f)
  const windows = restartWindows('a', 'b', 'c')

  assert.equal(r.cursor.read(windows), windows, 'the windows reach the restart unchanged')
  assert.deepEqual(onDisk(f), { version: 1, pending: ['x'], resumes: 2 }, 'a restart can still be cancelled here')

  r.cursor.stopping()

  assert.deepEqual(onDisk(f), { version: 1, pending: ['a', 'b', 'c'], resumes: 0 })
})

test('H2: a window leaves the cursor only once it is verified; a failed, skipped or rejected one stays, and every step reaches the restart unchanged', async () => {
  const f = fakeFs()
  const r = restartRun(f)
  const verified: ReopenStep = { ok: true }

  r.cursor.read(restartWindows('a', 'b', 'c', 'd', 'e'))
  r.cursor.stopping()

  assert.equal(await r.cursor.track('a', Promise.resolve(verified)), verified)
  assert.deepEqual(onDisk(f).pending, ['b', 'c', 'd', 'e'])
  assert.equal(await r.cursor.track('b', Promise.resolve(notReady)), notReady)
  assert.equal(await r.cursor.track('c', Promise.resolve('skipped' as const)), 'skipped')
  await assert.rejects(r.cursor.track('d', Promise.reject(new Error('the gate threw'))), /the gate threw/)
  assert.deepEqual(onDisk(f).pending, ['b', 'c', 'd', 'e'], 'a failed, skipped or rejected window stays')
  assert.equal(await r.cursor.track('e', Promise.resolve(verified)), verified)
  assert.deepEqual(onDisk(f), { version: 1, pending: ['b', 'c', 'd'], resumes: 0 })
})

test('H1: a restart drops a remainder parked for Retry when it stops the backend, not before; once it has verified every window, a Retry walks none of them', async () => {
  const f = fakeFs()
  const r = restartRun(f, { queueFails: ['b'] })

  r.store.begin(0)
  await r.queue.reopen(saved('a', 'b', 'c').entries)
  assert.deepEqual(r.queue.haltedIds, ['b', 'c'])
  assert.deepEqual(onDisk(f), { version: 1, pending: ['b', 'c'], resumes: 0 })

  r.cursor.read(restartWindows('a', 'b', 'c'))
  assert.deepEqual(
    r.queue.haltedIds,
    ['b', 'c'],
    'reading the saved windows drops nothing: the restart can still be cancelled'
  )

  r.cursor.stopping()
  assert.deepEqual(r.queue.haltedIds, [])
  assert.deepEqual(
    onDisk(f),
    { version: 1, pending: ['a', 'b', 'c'], resumes: 0 },
    "the restart's own windows replace the remainder"
  )

  for (const windowId of ['a', 'b', 'c']) {
    await r.cursor.track(windowId, Promise.resolve({ ok: true }))
  }

  assert.equal(f.state.text, null)

  // "Retry remaining windows" with no halted queue resumes from the cursor (main.ts resumeReopenSessionWindows).
  const opened: string[] = []

  const retry = await resumeFromCursor<Entry>({
    store: r.store,
    loadSaved: () => saved('a', 'b', 'c'),
    isForgotten: noneForgotten,
    reopen: async entries => void opened.push(...entries.map(entry => entry.windowId))
  })

  assert.deepEqual(retry, { ok: false, reason: 'nothing', error: 'nothing to resume' })
  assert.deepEqual(await r.queue.resume(), { ok: false, error: 'nothing to resume' })
  assert.deepEqual(opened, [])
})

test('H2: a restart that read no saved window takes nothing over: a remainder parked for Retry and its cursor stay', async () => {
  const f = fakeFs()
  const r = restartRun(f, { queueFails: ['b'] })

  r.store.begin(0)
  await r.queue.reopen(saved('a', 'b', 'c').entries)

  // main.ts readSessionWindowsState reads an unreadable layout as no windows; the restart then reopens none.
  r.cursor.read([])
  r.cursor.stopping()

  assert.deepEqual(r.queue.haltedIds, ['b', 'c'])
  assert.deepEqual(onDisk(f), { version: 1, pending: ['b', 'c'], resumes: 0 })
  assert.deepEqual(await r.cursor.track('b', Promise.resolve({ ok: true })), { ok: true })
  assert.deepEqual(onDisk(f), { version: 1, pending: ['b', 'c'], resumes: 0 }, 'a step of that restart moves nothing')
})

test('H2: a restart that stops the backend while a reopen is running leaves that reopen its remainder and its cursor', async () => {
  const f = fakeFs()
  const store = createReopenCursorStore(f.fs, f.log)
  const waiting: (() => void)[] = []

  const queue = createReopenQueue<Entry>({
    runEntry: () => new Promise<ReopenStep>(resolve => waiting.push(() => resolve({ ok: true }))),
    onHalt: () => undefined,
    onProgress: ids => store.track(ids)
  })

  const cursor = createRestartReopenCursor({ store, queue, isForgotten: noneForgotten, log: f.log })

  // "Reopen Saved Session Windows" started after the restart's last check, while its record was being written.
  store.begin(0)
  const running = queue.reopen(saved('a', 'b').entries)

  cursor.read(restartWindows('a', 'b', 'c'))
  cursor.stopping()

  assert.deepEqual(onDisk(f), { version: 1, pending: ['a', 'b'], resumes: 0 }, "the running reopen's cursor stands")
  assert.ok(
    f.logs.some(line => line.includes('a reopen is running')),
    f.logs.join('\n')
  )
  assert.deepEqual(await cursor.track('c', Promise.resolve({ ok: true })), { ok: true })
  assert.deepEqual(onDisk(f), { version: 1, pending: ['a', 'b'], resumes: 0 })

  waiting.shift()?.()
  await new Promise(resolve => setTimeout(resolve, 0))
  waiting.shift()?.()
  await running
  assert.equal(f.state.text, null)
})

test('H2: a cursor save that fails is logged and the restart goes on: every step still reaches it unchanged', async () => {
  const f = fakeFs()
  const r = restartRun(f)
  const verified: ReopenStep = { ok: true }

  r.cursor.read(restartWindows('a', 'b'))
  f.state.writeError = new Error('ENOSPC: no space left on device')

  assert.doesNotThrow(() => r.cursor.stopping())
  assert.equal(f.state.text, null, 'the store fails closed: no cursor rather than a wrong one')
  assert.equal(await r.cursor.track('a', Promise.resolve(verified)), verified)
  assert.equal(await r.cursor.track('b', Promise.resolve(notReady)), notReady)
  assert.equal(
    f.logs.filter(line => line.startsWith('[backend-restart] reopen progress could not be saved')).length,
    2,
    f.logs.join('\n')
  )
})

test('H2: cursor bookkeeping that throws never fails the restart, nor turns a verified window into a failure', async () => {
  const f = fakeFs()
  const store = createReopenCursorStore(f.fs, f.log)
  const queue = createReopenQueue<Entry>({ runEntry: async () => ({ ok: true }), onHalt: () => undefined })
  const verified: ReopenStep = { ok: true }
  let lookupFails = false

  const cursor = createRestartReopenCursor({
    store,
    queue,
    isForgotten: () => {
      if (lookupFails) {
        throw new Error('layout lookup failed')
      }

      return false
    },
    log: f.log
  })

  cursor.read(restartWindows('a', 'b'))
  cursor.stopping()
  lookupFails = true

  assert.equal(await cursor.track('a', Promise.resolve(verified)), verified)
  assert.ok(
    f.logs.some(line => line.includes('layout lookup failed')),
    f.logs.join('\n')
  )

  cursor.read(restartWindows('a', 'b'))
  assert.doesNotThrow(() => cursor.stopping())
})

test('H2: a step that settles after a later restart stopped the backend leaves that restart its cursor', async () => {
  const f = fakeFs()
  const r = restartRun(f)
  let settleB!: (step: ReopenStep) => void

  r.cursor.read(restartWindows('a', 'b'))
  r.cursor.stopping()

  // b's opener is still running when the restart moves past it (its 45 s skip, backend-restart-command.ts).
  const late = r.cursor.track(
    'b',
    new Promise<ReopenStep>(resolve => {
      settleB = resolve
    })
  )

  await r.cursor.track('a', Promise.resolve({ ok: true }))
  assert.deepEqual(onDisk(f).pending, ['b'])

  r.cursor.read(restartWindows('a', 'b', 'c'))
  r.cursor.stopping()
  settleB({ ok: true })
  await late

  assert.deepEqual(onDisk(f), { version: 1, pending: ['a', 'b', 'c'], resumes: 0 })
})

test('H2: once a Reopen or a Retry has begun on the cursor, a restart step that settles later leaves it alone', async () => {
  const f = fakeFs()
  const r = restartRun(f, { queueFails: ['c'] })
  let settleB!: (step: ReopenStep) => void

  r.cursor.read(restartWindows('a', 'b', 'c'))
  r.cursor.stopping()

  const late = r.cursor.track(
    'b',
    new Promise<ReopenStep>(resolve => {
      settleB = resolve
    })
  )

  // "Reopen Saved Session Windows" (main.ts reopenSessionWindows) runs meanwhile, and halts at c.
  r.store.begin(0)
  await r.queue.reopen(saved('a', 'b', 'c').entries)
  assert.deepEqual(onDisk(f), { version: 1, pending: ['c'], resumes: 0 })

  settleB({ ok: true })
  await late

  assert.deepEqual(onDisk(f), { version: 1, pending: ['c'], resumes: 0 }, "the Reopen's remainder stands")
})

test('H2: a window forgotten while the restart runs is not written back to the cursor', async () => {
  const f = fakeFs()
  const forgotten = new Set<string>()
  const r = restartRun(f, { forgotten })

  r.cursor.read(restartWindows('a', 'b', 'c'))
  r.cursor.stopping()

  // "Close and Forget This Window" on b (main.ts forgetAndCloseWindow) drops it from the cursor file...
  forgotten.add('b')
  r.store.forget('b')
  assert.deepEqual(onDisk(f).pending, ['a', 'c'])

  // ...and the restart's next save does not put it back.
  await r.cursor.track('a', Promise.resolve({ ok: true }))
  assert.deepEqual(onDisk(f), { version: 1, pending: ['c'], resumes: 0 })
})

test('J: a restart is under way from read() until finished(): its own stop and steps do not end it, an empty read still starts it, and finished() is safe to repeat', async () => {
  const f = fakeFs()
  const r = restartRun(f)

  assert.equal(r.cursor.isRunning, false, 'no restart has read the saved windows yet')
  r.cursor.finished()
  assert.equal(r.cursor.isRunning, false, 'finished() with no restart under way changes nothing')

  r.cursor.read(restartWindows('a', 'b'))
  assert.equal(r.cursor.isRunning, true, 'reading the saved windows is the restart taking on their reopen')

  r.cursor.stopping()
  await r.cursor.track('a', Promise.resolve({ ok: true }))
  await r.cursor.track('b', Promise.resolve(notReady))
  assert.equal(r.cursor.isRunning, true, 'only the end of its request ends it, not its own stop or steps')

  r.cursor.finished()
  r.cursor.finished()
  assert.equal(r.cursor.isRunning, false)
  assert.deepEqual(onDisk(f), { version: 1, pending: ['b'], resumes: 0 }, 'finished() leaves the cursor as it was')

  // A saved layout that reads as no window still restarts the backend.
  r.cursor.read([])
  assert.equal(r.cursor.isRunning, true)
  r.cursor.finished()
  assert.equal(r.cursor.isRunning, false)
})
