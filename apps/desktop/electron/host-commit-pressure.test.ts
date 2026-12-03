/**
 * S5 host commit-pressure awareness (HERMES-HANDOFF-2026-11-23 §S5): the main-process half.
 * Everything here runs on injected counter data, an injected clock and an injected execFile;
 * nothing reads the real machine, and nothing creates memory pressure.
 */

import assert from 'node:assert/strict'

import { test } from 'vitest'

import {
  createHostCommitPressureMonitor,
  HOST_COMMIT_POLICY,
  type HostCommitPressureState,
  type HostCommitRead,
  initialHostCommitState,
  parseHostCommitOutput,
  readHostCommitViaPowerShell,
  reduceHostCommitRead
} from './host-commit-pressure'

const GiB = 1024 ** 3
// A commit limit that makes every percentage below an exact whole number of bytes.
const LIMIT = 100_000_000_000

const firefox = { name: 'firefox', processCount: 3, privateCommitBytes: 6 * GiB }

function okRead(percent: number): HostCommitRead {
  return {
    commit: { ok: true, committedBytes: Math.round((LIMIT * percent) / 100), limitBytes: LIMIT },
    consumers: { ok: true, top: [firefox] }
  }
}

function unavailableRead(reason = 'Get-CimInstance: Invalid class'): HostCommitRead {
  return { commit: { ok: false, reason }, consumers: { ok: false, reason } }
}

/** Feed [atMs, read] steps through the reducer and return the state after each one. */
function run(steps: Array<[number, HostCommitRead]>): HostCommitPressureState[] {
  let state = initialHostCommitState(true)
  const states: HostCommitPressureState[] = []

  for (const [at, read] of steps) {
    state = reduceHostCommitRead(state, read, at)
    states.push(state)
  }

  return states
}

/** Readings every `stepS` seconds from `fromS` to `toS` inclusive. */
function every(fromS: number, toS: number, stepS: number, read: HostCommitRead): Array<[number, HostCommitRead]> {
  const steps: Array<[number, HostCommitRead]> = []

  for (let s = fromS; s <= toS; s += stepS) {
    steps.push([s * 1000, read])
  }

  return steps
}

const levels = (states: HostCommitPressureState[]) => states.map(state => state.level)

test('exactly 85.0% never warns, however long it lasts; any reading above 85% warns at once', () => {
  assert.ok(run(every(0, 600, 15, okRead(85))).every(state => state.level === 'normal'))
  assert.deepEqual(levels(run([[0, okRead(85.01)]])), ['warning'])
})

test('exactly 90.0% held for ten minutes warns but never recommends a restart', () => {
  assert.ok(run(every(0, 600, 15, okRead(90))).every(state => state.level === 'warning'))
})

test('above 90% recommends a backend restart only after 60 s of continuous readings', () => {
  assert.deepEqual(levels(run(every(0, 60, 15, okRead(90.01)))), [
    'warning',
    'warning',
    'warning',
    'warning',
    'restart-recommended'
  ])
})

test('an unavailable reading breaks the 90% run, and nothing is counted across it', () => {
  const states = run([
    ...every(0, 45, 15, okRead(95)),
    [55_000, unavailableRead()],
    ...every(70, 130, 15, okRead(95))
  ])

  // 70 s is the new run's start: 115 s is only 45 s into it, 130 s completes it.
  assert.deepEqual(levels(states), [
    'warning',
    'warning',
    'warning',
    'warning',
    'warning',
    'warning',
    'warning',
    'warning',
    'warning',
    'restart-recommended'
  ])
})

test('a gap longer than the sample tolerance breaks the run instead of faking continuity', () => {
  const gap = HOST_COMMIT_POLICY.maxSampleGapMs + 1
  const late = (ms: number): [number, HostCommitRead] => [ms + gap, okRead(95)]

  // Counted across the gap, the run would already be 71 s old at the fourth reading.
  const states = run([[0, okRead(95)], [15_000, okRead(95)], late(15_000), late(30_000), late(45_000), late(60_000), late(75_000)])

  assert.deepEqual(levels(states), [
    'warning',
    'warning',
    'warning',
    'warning',
    'warning',
    'warning',
    'restart-recommended'
  ])
})

test('the warning clears only after readings stay at or below 83% for 30 s', () => {
  const states = run([
    [0, okRead(86)],
    ...every(15, 60, 15, okRead(84)),
    [75_000, okRead(83)],
    [90_000, okRead(83)],
    [105_000, okRead(83)]
  ])

  assert.deepEqual(levels(states), [
    'warning',
    'warning',
    'warning',
    'warning',
    'warning',
    'warning',
    'warning',
    'normal'
  ])
})

test('readings wobbling across 85% do not flap the warning', () => {
  const steps: Array<[number, HostCommitRead]> = []

  for (let i = 0; i < 40; i += 1) {
    steps.push([i * 15_000, okRead(i % 2 ? 84.99 : 85.01)])
  }

  assert.ok(run(steps).every(state => state.level === 'warning'))
})

test('recovery is not counted across an unavailable reading', () => {
  const states = run([
    [0, okRead(86)],
    [15_000, okRead(80)],
    [30_000, unavailableRead()],
    [45_000, okRead(80)],
    [60_000, okRead(80)],
    [75_000, okRead(80)]
  ])

  // 15 s and 45 s are 30 s apart, but the unavailable reading between them restarts the hold at 45 s.
  assert.deepEqual(levels(states), ['warning', 'warning', 'warning', 'warning', 'warning', 'normal'])
})

test('a restart recommendation clears back to a warning after 30 s at or below 88%', () => {
  const states = run([
    ...every(0, 60, 15, okRead(95)),
    ...every(75, 105, 15, okRead(89)),
    ...every(120, 150, 15, okRead(88))
  ])

  assert.deepEqual(levels(states).slice(4), [
    'restart-recommended',
    'restart-recommended',
    'restart-recommended',
    'restart-recommended',
    'restart-recommended',
    'restart-recommended',
    'warning'
  ])
})

test('an unavailable reading is reported as unavailable: never 0%, never cleared, and counted', () => {
  const [first, second] = run([[0, okRead(91)], [15_000, unavailableRead('Get-CimInstance: Invalid class')]])

  assert.deepEqual(second.reading, { status: 'unavailable', at: 15_000, reason: 'Get-CimInstance: Invalid class' })
  assert.deepEqual(second.lastOk, first.lastOk)
  assert.equal(second.level, 'warning')
  assert.equal(second.unavailableReads, 1)
  assert.equal(second.consecutiveUnavailable, 1)

  const [fresh] = run([[0, unavailableRead()]])

  assert.equal(fresh.level, 'normal')
  assert.equal(fresh.reading.status, 'unavailable')
  assert.equal(fresh.lastOk, null)
})

test('invalid or missing commit counters parse as unavailable: never 0, never a physical-RAM figure', () => {
  const unusable = [
    '',
    'not json',
    JSON.stringify({ committed: null, limit: null, commitError: 'Get-CimInstance: Invalid class' }),
    JSON.stringify({ committed: 50, limit: 0 }),
    JSON.stringify({ committed: 0, limit: 100 }),
    JSON.stringify({ committed: -1, limit: 100 }),
    JSON.stringify({ committed: 101, limit: 100 }),
    JSON.stringify({ committed: '50', limit: '100' }),
    JSON.stringify({ committed: 50.5, limit: 100 }),
    // Physical RAM is not a commit reading, whatever it is called.
    JSON.stringify({ totalPhys: 68_719_476_736, availPhys: 8_589_934_592, ullTotalPageFile: 1, ullAvailPageFile: 1 })
  ]

  for (const stdout of unusable) {
    assert.equal(parseHostCommitOutput(stdout).commit.ok, false, stdout)
  }

  assert.deepEqual(
    parseHostCommitOutput(JSON.stringify({ committed: 61_000_000_000, limit: 68_000_000_000, processes: [] })).commit,
    { ok: true, committedBytes: 61_000_000_000, limitBytes: 68_000_000_000 }
  )
})

test('top consumers are per-process private commit summed by image name, largest first, names only', () => {
  const read = parseHostCommitOutput(
    JSON.stringify({
      committed: 90,
      limit: 100,
      processes: [
        { n: 'firefox', b: 2 * GiB, MainWindowTitle: 'Bank statement - Mozilla Firefox', Path: 'C:\\Users\\someone\\firefox.exe' },
        { n: 'firefox', b: 3 * GiB },
        { n: 'firefox', b: GiB },
        { n: 'python', b: 4 * GiB },
        { n: 'Code', b: GiB / 2 },
        { n: 'Code', b: GiB / 2 },
        { n: 'svchost', b: GiB / 4 },
        { n: 'broken', b: 'lots' },
        { n: '', b: GiB },
        { b: GiB }
      ]
    })
  )

  assert.deepEqual(read.consumers, {
    ok: true,
    top: [
      { name: 'firefox', processCount: 3, privateCommitBytes: 6 * GiB },
      { name: 'python', processCount: 1, privateCommitBytes: 4 * GiB },
      { name: 'Code', processCount: 2, privateCommitBytes: GiB }
    ]
  })
  assert.equal(JSON.stringify(read).includes('Bank'), false)
  assert.equal(JSON.stringify(read).includes('someone'), false)
})

test('consumer detail unavailable degrades to best effort: pressure is still evaluated', () => {
  const read = parseHostCommitOutput(
    JSON.stringify({ committed: 92, limit: 100, processes: null, processError: 'UnauthorizedAccessException' })
  )

  assert.equal(read.commit.ok, true)
  assert.deepEqual(read.consumers, { ok: false, reason: 'the process list could not be read (UnauthorizedAccessException)' })

  const [state] = run([[0, read]])

  assert.equal(state.level, 'warning')
  assert.deepEqual(state.consumers, {
    status: 'unavailable',
    reason: 'the process list could not be read (UnauthorizedAccessException)'
  })
})

type ExecCall = { file: string; args: string[]; options: Record<string, unknown> }

function fakeExecFile(answer: (call: ExecCall) => { error?: Error | null; stdout?: string; stderr?: string }) {
  const calls: ExecCall[] = []

  const execFile = (file: string, args: string[], options: Record<string, unknown>, callback: Function) => {
    const call = { file, args: [...args], options }
    calls.push(call)
    const { error = null, stdout = '', stderr = '' } = answer(call)
    queueMicrotask(() => callback(error, stdout, stderr))

    return { stdin: { end() {} } }
  }

  return { calls, execFile }
}

const WINDOWS = { SystemRoot: 'C:\\Windows' }

const READING = JSON.stringify({
  committed: 61_000_000_000,
  limit: 68_000_000_000,
  processes: [{ n: 'firefox', b: GiB }]
})

test('the collector runs one hidden, non-interactive PowerShell read and parses its output', async () => {
  const { calls, execFile } = fakeExecFile(() => ({ stdout: READING }))
  const controller = new AbortController()
  const read = await readHostCommitViaPowerShell({ execFile, env: { SystemRoot: 'C:\\Windows' }, signal: controller.signal })

  assert.equal(calls.length, 1)
  const [{ file, args, options }] = calls
  assert.equal(file, 'C:\\Windows\\System32\\WindowsPowerShell\\v1.0\\powershell.exe')
  assert.ok(args.includes('-NoProfile'))
  assert.ok(args.includes('-NonInteractive'))
  assert.equal(args[args.indexOf('-WindowStyle') + 1], 'Hidden')
  assert.ok(args.includes('-EncodedCommand'))
  assert.equal(options.windowsHide, true)
  assert.equal(options.shell, undefined)
  assert.equal(options.detached, undefined)
  assert.ok(Number(options.timeout) > 0)
  // The caller's signal reaches execFile, so aborting it kills the reader process.
  assert.equal(options.signal, controller.signal)
  assert.deepEqual(read.commit, { ok: true, committedBytes: 61_000_000_000, limitBytes: 68_000_000_000 })
})

test('a failed, timed-out or unstartable PowerShell read is unavailable, not zero', async () => {
  const timedOut = Object.assign(new Error('Command failed'), { killed: true, signal: 'SIGTERM' })
  const late = fakeExecFile(() => ({ error: timedOut }))
  const lateRead = await readHostCommitViaPowerShell({ execFile: late.execFile, env: WINDOWS, timeoutMs: 20_000 })

  assert.equal(late.calls[0].file, 'C:\\Windows\\System32\\WindowsPowerShell\\v1.0\\powershell.exe')
  assert.equal(lateRead.commit.ok, false)
  assert.match(lateRead.commit.ok ? '' : lateRead.commit.reason, /timed out after 20000 ms/)
  assert.equal(lateRead.consumers.ok, false)

  const missing = () => {
    throw Object.assign(new Error('spawn powershell.exe ENOENT'), { code: 'ENOENT' })
  }

  const missingRead = await readHostCommitViaPowerShell({ execFile: missing, env: WINDOWS })

  assert.equal(missingRead.commit.ok, false)
  assert.match(missingRead.commit.ok ? '' : missingRead.commit.reason, /ENOENT/)
})

test('without an absolute Windows root the reader refuses to guess: no PATH lookup, no spawn, honest unavailable', async () => {
  for (const env of [{}, { SystemRoot: 'Windows' }, { SystemRoot: '', windir: '.\\Windows' }]) {
    const { calls, execFile } = fakeExecFile(() => ({ stdout: READING }))
    const read = await readHostCommitViaPowerShell({ execFile, env })

    assert.equal(calls.length, 0, JSON.stringify(env))
    assert.deepEqual(read, {
      commit: { ok: false, reason: 'Windows PowerShell could not be located (no absolute SystemRoot)' },
      consumers: { ok: false, reason: 'Windows PowerShell could not be located (no absolute SystemRoot)' }
    })
  }

  // windir stands in for a missing SystemRoot, as long as it is absolute.
  const { calls, execFile } = fakeExecFile(() => ({ stdout: READING }))
  await readHostCommitViaPowerShell({ execFile, env: { SystemRoot: '', windir: 'D:\\WINDOWS' } })
  assert.equal(calls[0].file, 'D:\\WINDOWS\\System32\\WindowsPowerShell\\v1.0\\powershell.exe')
})

test('failure reasons are a fixed vocabulary: raw OS error text (paths, user names) never reaches the state', async () => {
  const leak = 'C:\\Users\\someone\\Documents\\secret.ps1'
  const reasons: string[] = []
  const reasonOf = (half: { ok: boolean; reason?: string }) => (half.ok ? '' : String(half.reason))

  const parsed = [
    parseHostCommitOutput(JSON.stringify({ commitError: `Access to ${leak} is denied`, processError: `Cannot open ${leak}` })),
    parseHostCommitOutput(JSON.stringify({ commitError: 'CimException', processError: 'Win32Exception', committed: null })),
    parseHostCommitOutput(JSON.stringify({ committed: leak, limit: 100, processes: [] }))
  ]

  assert.equal(reasonOf(parsed[0].commit), 'the Windows commit counters could not be read')
  assert.equal(reasonOf(parsed[0].consumers), 'the process list could not be read')
  assert.equal(reasonOf(parsed[1].commit), 'the Windows commit counters could not be read (CimException)')
  assert.equal(reasonOf(parsed[1].consumers), 'the process list could not be read (Win32Exception)')
  assert.equal(reasonOf(parsed[2].commit), 'the commit counters were unusable')
  reasons.push(...parsed.flatMap(read => [reasonOf(read.commit), reasonOf(read.consumers)]))

  const exited = fakeExecFile(() => ({
    error: Object.assign(new Error(`Command failed: ${leak}`), { code: 1 }),
    stderr: `At ${leak}:1 char:1\r\nAccess is denied`
  }))

  const exitedRead = await readHostCommitViaPowerShell({ execFile: exited.execFile, env: WINDOWS })
  assert.equal(reasonOf(exitedRead.commit), 'powershell.exe exited with code 1')
  reasons.push(reasonOf(exitedRead.commit))

  const oddCode = fakeExecFile(() => ({ error: Object.assign(new Error(leak), { code: leak }) }))
  const oddCodeRead = await readHostCommitViaPowerShell({ execFile: oddCode.execFile, env: WINDOWS })
  assert.equal(reasonOf(oddCodeRead.commit), 'could not run powershell.exe')
  reasons.push(reasonOf(oddCodeRead.commit))

  // Each way execFile can end a read keeps its own label (a maxBuffer kill is not a timeout).
  const endings: Array<[Error, string]> = [
    [Object.assign(new Error('stdout maxBuffer length exceeded'), { code: 'ERR_CHILD_PROCESS_STDIO_MAXBUFFER' }), 'the commit reader printed too much output'],
    [Object.assign(new Error('The operation was aborted'), { code: 'ABORT_ERR', name: 'AbortError' }), 'the commit read was cancelled'],
    [Object.assign(new Error(`Command failed: ${leak}`), { code: null, signal: 'SIGKILL' }), 'powershell.exe was stopped (SIGKILL)'],
    [Object.assign(new Error('spawn powershell.exe ENOENT'), { code: 'ENOENT' }), 'could not run powershell.exe (ENOENT)']
  ]

  for (const [error, expected] of endings) {
    const ended = fakeExecFile(() => ({ error }))
    const endedRead = await readHostCommitViaPowerShell({ execFile: ended.execFile, env: WINDOWS })
    assert.equal(reasonOf(endedRead.commit), expected)
    reasons.push(reasonOf(endedRead.commit))
  }

  const unstartable = () => {
    throw Object.assign(new Error(`spawn ${leak} EACCES`), { code: 'EACCES' })
  }

  const unstartableRead = await readHostCommitViaPowerShell({ execFile: unstartable, env: WINDOWS })
  assert.equal(reasonOf(unstartableRead.commit), 'could not start the commit reader (EACCES)')
  reasons.push(reasonOf(unstartableRead.commit))

  const monitor = createHostCommitPressureMonitor({
    supported: true,
    read: async () => {
      throw new Error(`boom in ${leak}`)
    },
    now: () => 0,
    setTimer: () => null,
    clearTimer: () => undefined,
    publish: () => undefined
  })

  await monitor.pollNow()
  const { reading } = monitor.state()
  assert.equal(reading.status === 'unavailable' ? reading.reason : '', 'the commit read failed')
  reasons.push(reading.status === 'unavailable' ? reading.reason : '')

  for (const reason of reasons) {
    assert.equal(reason.includes('someone'), false, reason)
    assert.equal(reason.includes('\\'), false, reason)
  }
})

type FakeTimer = { callback: () => void; ms: number; cleared: boolean }

function fakeScheduler() {
  const timers: FakeTimer[] = []

  return {
    timers,
    setTimer: (callback: () => void, ms: number) => {
      const timer = { callback, ms, cleared: false }
      timers.push(timer)

      return timer
    },
    clearTimer: (timer: unknown) => {
      if (timer) {
        ;(timer as FakeTimer).cleared = true
      }
    },
    pending: () => timers.filter(timer => !timer.cleared)
  }
}

test('the monitor polls in the background on the policy cadence and publishes every reading', async () => {
  const scheduler = fakeScheduler()
  const reads = [okRead(50), okRead(86), unavailableRead(), unavailableRead(), unavailableRead()]
  const published: HostCommitPressureState[] = []
  let readCount = 0
  let now = 0

  const monitor = createHostCommitPressureMonitor({
    supported: true,
    read: async () => reads[readCount++],
    now: () => now,
    setTimer: scheduler.setTimer,
    clearTimer: scheduler.clearTimer,
    publish: state => published.push(state)
  })

  monitor.start()
  assert.equal(readCount, 0)
  assert.deepEqual(
    scheduler.pending().map(timer => timer.ms),
    [HOST_COMMIT_POLICY.firstPollDelayMs]
  )

  const delays: number[] = []

  for (let i = 0; i < reads.length; i += 1) {
    const [timer] = scheduler.pending()
    timer.cleared = true
    now += timer.ms
    timer.callback()
    await monitor.pollNow()
    delays.push(scheduler.pending()[0].ms)
  }

  assert.equal(readCount, 5)
  assert.deepEqual(
    published.map(state => [state.seq, state.level, state.reading.status]),
    [
      [1, 'normal', 'ok'],
      [2, 'warning', 'ok'],
      [3, 'warning', 'unavailable'],
      [4, 'warning', 'unavailable'],
      [5, 'warning', 'unavailable']
    ]
  )
  // Normal polls slowly, pressure polls faster, and repeated failures back off.
  assert.deepEqual(delays, [
    HOST_COMMIT_POLICY.idlePollIntervalMs,
    HOST_COMMIT_POLICY.pollIntervalMs,
    HOST_COMMIT_POLICY.pollIntervalMs,
    HOST_COMMIT_POLICY.pollIntervalMs,
    HOST_COMMIT_POLICY.unavailablePollIntervalMs
  ])
  assert.ok(HOST_COMMIT_POLICY.maxSampleGapMs > HOST_COMMIT_POLICY.pollIntervalMs + HOST_COMMIT_POLICY.readTimeoutMs)
})

test('overlapping poll requests share one read, and stop() cancels the read in flight and drops its late result', async () => {
  const scheduler = fakeScheduler()
  const published: HostCommitPressureState[] = []
  let release: () => void = () => undefined
  const gate = new Promise<void>(resolve => (release = resolve))
  let reads = 0
  let signal: AbortSignal | undefined

  const monitor = createHostCommitPressureMonitor({
    supported: true,
    read: async readSignal => {
      reads += 1
      signal = readSignal
      await gate

      return okRead(95)
    },
    now: () => 0,
    setTimer: scheduler.setTimer,
    clearTimer: scheduler.clearTimer,
    publish: state => published.push(state)
  })

  monitor.start()
  const first = monitor.pollNow()
  const second = monitor.pollNow()
  assert.equal(reads, 1)
  assert.equal(signal?.aborted, false)

  monitor.stop()
  // Quitting must not leave a hidden powershell.exe running: the read in flight is aborted (execFile kills it).
  assert.equal(signal?.aborted, true)
  release()
  await Promise.all([first, second])

  assert.equal(published.length, 0)
  assert.equal(scheduler.pending().length, 0)
})

test('a publish that throws (one window failing) cannot stop the monitor', async () => {
  const scheduler = fakeScheduler()
  let publishCalls = 0

  const monitor = createHostCommitPressureMonitor({
    supported: true,
    read: async () => okRead(50),
    now: () => 0,
    setTimer: scheduler.setTimer,
    clearTimer: scheduler.clearTimer,
    publish: () => {
      publishCalls += 1

      if (publishCalls === 1) {
        throw new Error('Object has been destroyed')
      }
    }
  })

  monitor.start()

  for (let i = 0; i < 2; i += 1) {
    const [timer] = scheduler.pending()
    timer.cleared = true
    timer.callback()
    await monitor.pollNow()
  }

  assert.equal(publishCalls, 2)
  assert.equal(monitor.state().seq, 2)
  assert.deepEqual(
    scheduler.pending().map(timer => timer.ms),
    [HOST_COMMIT_POLICY.idlePollIntervalMs]
  )
})

test('off Windows the monitor reports unsupported and never reads', async () => {
  const scheduler = fakeScheduler()
  let reads = 0

  const monitor = createHostCommitPressureMonitor({
    supported: false,
    read: async () => {
      reads += 1

      return okRead(99)
    },
    now: () => 0,
    setTimer: scheduler.setTimer,
    clearTimer: scheduler.clearTimer,
    publish: () => undefined
  })

  monitor.start()
  await monitor.pollNow()

  assert.equal(reads, 0)
  assert.equal(scheduler.timers.length, 0)
  assert.equal(monitor.state().supported, false)
  assert.equal(monitor.state().reading.status, 'pending')
})

test('reaching the restart recommendation only publishes state: the sole process ever started is the hidden read', async () => {
  const { calls, execFile } = fakeExecFile(() => ({
    stdout: JSON.stringify({ committed: 95, limit: 100, processes: [{ n: 'python', b: GiB }] })
  }))

  const published: HostCommitPressureState[] = []
  let now = 0

  const monitor = createHostCommitPressureMonitor({
    supported: true,
    read: () => readHostCommitViaPowerShell({ execFile, env: WINDOWS }),
    now: () => now,
    setTimer: () => null,
    clearTimer: () => undefined,
    publish: state => published.push(state)
  })

  for (let t = 0; t <= 120_000; t += 15_000) {
    now = t
    await monitor.pollNow()
  }

  assert.equal(published.at(-1)?.level, 'restart-recommended')
  assert.equal(calls.length, 9)

  for (const call of calls) {
    assert.equal(call.file, calls[0].file)
    assert.deepEqual(call.args, calls[0].args)
    assert.equal(call.options.windowsHide, true)
  }
})
