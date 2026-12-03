/**
 * host-commit-pressure.ts — S5 host commit-pressure awareness (HERMES-HANDOFF-2026-11-23 §S5).
 *
 * The 11-17 BSOD (0x3B NO_MEMORY) followed about 20 h at 91-98% system commit. Electron owns machine facts
 * (apps/desktop/AGENTS.md), so main reads the Windows commit charge itself: the reading keeps working while the
 * backend (usually the process worth restarting) is stalled, and it describes this desktop's own host even when the
 * backend is remote.
 *
 * What is read, and why this source:
 * - System commit = `\Memory\Committed Bytes` / `\Memory\Commit Limit`, the counter pair the spec names, read through
 *   WMI's raw performance class `Win32_PerfRawData_PerfOS_Memory` (`CommittedBytes`, `CommitLimit`, both in bytes,
 *   from one kernel snapshot). Its property names are not localized, unlike PDH counter paths. This is not physical or
 *   available RAM, and not MEMORYSTATUSEX's page-file fields, which give the calling process's view (capped by its
 *   job object). There is no fallback to either: an unreadable counter is reported as unavailable.
 * - Top consumers = each process's private commit (`Get-Process` `PrivateMemorySize64`, the `\Process(*)\Private
 *   Bytes` counter: its committed private memory, not its working set), summed by image name. Only the image name
 *   leaves PowerShell: no window titles, paths or command lines.
 * - One short-lived PowerShell 5.1 process per read, hidden: `windowsHide` (CREATE_NO_WINDOW with piped stdio),
 *   `-WindowStyle Hidden`, `-NonInteractive -NoProfile`, by absolute path only (never a PATH lookup). No window, no
 *   console flash. stop() aborts a read in flight, so quitting leaves no reader behind.
 * - Failure reasons are a fixed vocabulary: raw OS error text (which can carry paths or user names) never enters the
 *   state that is broadcast to every window. Only identifier-like tokens ride along (an exception type name, an errno
 *   code, an exit code).
 *
 * The policy is HOST_COMMIT_POLICY. Nothing here acts on the machine: no restart, no window, and the only process it
 * ever ends is its own reader (on timeout or stop). The restart recommendation is only state; the renderer words it as
 * advice that names the existing "Restart backend" command.
 */

import path from 'node:path'
import { performance } from 'node:perf_hooks'

import { hiddenWindowsChildOptions } from './windows-child-options'

export const HOST_COMMIT_POLICY = {
  /** Warn when commit is strictly above this percent of the limit: exactly 85.0% does not warn. */
  warnAbovePercent: 85,
  /** A warning clears once readings stay at or below this for clearHoldMs, with no gap. */
  warningClearAtOrBelowPercent: 83,
  /** Recommend a backend restart when commit stays strictly above this for restartSustainMs. */
  restartAbovePercent: 90,
  /** Long enough to pass over a build's or a big load's spike, far shorter than the hours that preceded the BSOD. */
  restartSustainMs: 60_000,
  /** A restart recommendation falls back to a warning once readings stay at or below this for clearHoldMs. */
  restartClearAtOrBelowPercent: 88,
  clearHoldMs: 30_000,
  /** Readings further apart than this are not continuous: a sustained run or a clearing hold starts again. */
  maxSampleGapMs: 40_000,
  /** Poll cadence while warning or recommending a restart. */
  pollIntervalMs: 15_000,
  /** Poll cadence while normal. */
  idlePollIntervalMs: 30_000,
  /** Poll cadence once unavailableBackoffAfter reads in a row were unavailable. */
  unavailablePollIntervalMs: 60_000,
  unavailableBackoffAfter: 3,
  /** The first read waits out boot, which runs its own PowerShell probes. */
  firstPollDelayMs: 10_000,
  /** One read's budget: PowerShell 5.1 cold starts take 2.4-8 s (#87169). */
  readTimeoutMs: 20_000,
  topConsumers: 3
} as const

export type HostCommitLevel = 'normal' | 'warning' | 'restart-recommended'

export interface HostCommitConsumer {
  /** Process image name without `.exe`. Never a window title, path or command line. */
  name: string
  processCount: number
  /** The sum of those processes' private commit (Private Bytes), in bytes. */
  privateCommitBytes: number
}

/** One collector read. Each half can fail on its own: missing consumer detail must not hide the pressure. */
export interface HostCommitRead {
  commit: { ok: true; committedBytes: number; limitBytes: number } | { ok: false; reason: string }
  consumers: { ok: true; top: HostCommitConsumer[] } | { ok: false; reason: string }
}

export interface HostCommitOkReading {
  /** Monitor clock (monotonic ms). */
  at: number
  committedBytes: number
  limitBytes: number
  percent: number
}

export interface HostCommitPressureState {
  /** False off Windows: the monitor never runs there and the renderer shows nothing. */
  supported: boolean
  /** Increments with every read, so the renderer can drop a state that arrives late. */
  seq: number
  level: HostCommitLevel
  /** The latest read. 'unavailable' carries no number: no 0, and no RAM figure, stands in for it. */
  reading:
    | { status: 'pending' }
    | ({ status: 'ok' } & HostCommitOkReading)
    | { status: 'unavailable'; at: number; reason: string }
  /** The last real reading, kept (and shown as the last one) while reads are unavailable. */
  lastOk: HostCommitOkReading | null
  consumers:
    | { status: 'pending' }
    | { status: 'ok'; top: HostCommitConsumer[] }
    | { status: 'unavailable'; reason: string }
  consecutiveUnavailable: number
  unavailableReads: number
  /** Continuity bookkeeping on the monitor clock; null means no run in progress. */
  lastOkAt: number | null
  restartRunSince: number | null
  warningClearSince: number | null
  restartClearSince: number | null
}

export function initialHostCommitState(supported: boolean): HostCommitPressureState {
  return {
    supported,
    seq: 0,
    level: 'normal',
    reading: { status: 'pending' },
    lastOk: null,
    consumers: { status: 'pending' },
    consecutiveUnavailable: 0,
    unavailableReads: 0,
    lastOkAt: null,
    restartRunSince: null,
    warningClearSince: null,
    restartClearSince: null
  }
}

/**
 * Fold one read into the state. Thresholds compare whole bytes (committed x 100 against limit x percent), so
 * "above 85%" is exact at the boundary. An unavailable read neither raises nor clears the level, and it ends every
 * run in progress: nothing is counted across it.
 */
export function reduceHostCommitRead(
  state: HostCommitPressureState,
  read: HostCommitRead,
  at: number
): HostCommitPressureState {
  const policy = HOST_COMMIT_POLICY
  const seq = state.seq + 1

  // Explicit `=== false` comparisons: this project builds without strictNullChecks, where a boolean-literal
  // discriminant does not narrow on truthiness.
  const consumers: HostCommitPressureState['consumers'] =
    read.consumers.ok === false
      ? { status: 'unavailable', reason: read.consumers.reason }
      : { status: 'ok', top: read.consumers.top }

  if (read.commit.ok === false) {
    return {
      ...state,
      seq,
      reading: { status: 'unavailable', at, reason: read.commit.reason },
      consumers,
      consecutiveUnavailable: state.consecutiveUnavailable + 1,
      unavailableReads: state.unavailableReads + 1,
      lastOkAt: null,
      restartRunSince: null,
      warningClearSince: null,
      restartClearSince: null
    }
  }

  const { committedBytes, limitBytes } = read.commit
  const above = (percent: number) => committedBytes * 100 > limitBytes * percent
  const atOrBelow = (percent: number) => committedBytes * 100 <= limitBytes * percent
  const elapsed = state.lastOkAt === null ? null : at - state.lastOkAt
  const continuous = elapsed !== null && elapsed >= 0 && elapsed <= policy.maxSampleGapMs

  // A run continues only through back-to-back qualifying readings; otherwise this reading starts it (or it ends).
  const run = (since: number | null, qualifies: boolean) => (qualifies ? (continuous && since !== null ? since : at) : null)

  const restartRunSince = run(state.restartRunSince, above(policy.restartAbovePercent))
  const warningClearSince = run(state.warningClearSince, atOrBelow(policy.warningClearAtOrBelowPercent))
  const restartClearSince = run(state.restartClearSince, atOrBelow(policy.restartClearAtOrBelowPercent))

  let level = state.level

  if (level === 'normal' && above(policy.warnAbovePercent)) {
    level = 'warning'
  }

  if (level !== 'restart-recommended' && restartRunSince !== null && at - restartRunSince >= policy.restartSustainMs) {
    level = 'restart-recommended'
  }

  if (level === 'restart-recommended' && restartClearSince !== null && at - restartClearSince >= policy.clearHoldMs) {
    level = 'warning'
  }

  if (level === 'warning' && warningClearSince !== null && at - warningClearSince >= policy.clearHoldMs) {
    level = 'normal'
  }

  const lastOk = { at, committedBytes, limitBytes, percent: (committedBytes / limitBytes) * 100 }

  return {
    ...state,
    seq,
    level,
    reading: { status: 'ok', ...lastOk },
    lastOk,
    consumers,
    consecutiveUnavailable: 0,
    lastOkAt: at,
    restartRunSince,
    warningClearSince,
    restartClearSince
  }
}

export function nextPollDelayMs(state: HostCommitPressureState): number {
  if (state.consecutiveUnavailable >= HOST_COMMIT_POLICY.unavailableBackoffAfter) {
    return HOST_COMMIT_POLICY.unavailablePollIntervalMs
  }

  return state.level === 'normal' ? HOST_COMMIT_POLICY.idlePollIntervalMs : HOST_COMMIT_POLICY.pollIntervalMs
}

const REASON_MAX = 200
const NAME_MAX = 64

const clip = (text: string) => (text.length > REASON_MAX ? `${text.slice(0, REASON_MAX - 1)}…` : text)
const isPositiveWholeBytes = (value: unknown): value is number => Number.isSafeInteger(value) && (value as number) > 0

/** Identifier-like only: no spaces, colons or slashes, so no message text, path or user name gets through. */
const SAFE_TOKEN = /^[A-Za-z0-9_.-]{1,64}$/

function safeToken(value: unknown): string | null {
  const text = typeof value === 'number' && Number.isInteger(value) ? String(value) : value

  return typeof text === 'string' && SAFE_TOKEN.test(text) ? text : null
}

/** A fixed reason, plus a safe token in brackets when there is one. */
function reasonWith(text: string, token: unknown): string {
  const safe = safeToken(token)

  return safe ? `${text} (${safe})` : text
}

const errorCode = (error: unknown) => (error && typeof error === 'object' ? (error as { code?: unknown }).code : undefined)

export const POWERSHELL_NOT_LOCATED = 'Windows PowerShell could not be located (no absolute SystemRoot)'

export function unavailableHostCommitRead(reason: string): HostCommitRead {
  const clipped = clip(reason)

  return { commit: { ok: false, reason: clipped }, consumers: { ok: false, reason: clipped } }
}

/** Group per-process private commit by image name, largest total first. Unusable rows are skipped, not zeroed. */
export function rankCommitConsumers(
  processes: Array<{ name: unknown; privateBytes: unknown }>,
  limit: number = HOST_COMMIT_POLICY.topConsumers
): HostCommitConsumer[] {
  const groups = new Map<string, HostCommitConsumer>()

  for (const process of processes) {
    const name = typeof process.name === 'string' ? process.name.trim().slice(0, NAME_MAX) : ''

    if (!name || !isPositiveWholeBytes(process.privateBytes)) {
      continue
    }

    const key = name.toLowerCase()
    const group = groups.get(key)

    if (group) {
      group.processCount += 1
      group.privateCommitBytes += process.privateBytes
    } else {
      groups.set(key, { name, processCount: 1, privateCommitBytes: process.privateBytes })
    }
  }

  return [...groups.values()]
    .sort((a, b) => b.privateCommitBytes - a.privateCommitBytes || a.name.localeCompare(b.name))
    .slice(0, limit)
}

/** Parse the collector's JSON. Never invents a number: anything unusable is an unavailable half with its reason. */
export function parseHostCommitOutput(stdout: string, topLimit: number = HOST_COMMIT_POLICY.topConsumers): HostCommitRead {
  let data: unknown

  try {
    data = JSON.parse(String(stdout ?? '').trim())
  } catch {
    return unavailableHostCommitRead('the commit reader printed no JSON')
  }

  if (!data || typeof data !== 'object' || Array.isArray(data)) {
    return unavailableHostCommitRead('the commit reader printed no reading')
  }

  const record = data as Record<string, unknown>

  return { commit: parseCommit(record), consumers: parseConsumers(record, topLimit) }
}

function parseCommit(record: Record<string, unknown>): HostCommitRead['commit'] {
  if (typeof record.commitError === 'string' && record.commitError) {
    return { ok: false, reason: reasonWith('the Windows commit counters could not be read', record.commitError) }
  }

  const { committed, limit } = record

  if (!isPositiveWholeBytes(committed) || !isPositiveWholeBytes(limit) || committed > limit) {
    return { ok: false, reason: 'the commit counters were unusable' }
  }

  return { ok: true, committedBytes: committed, limitBytes: limit }
}

function parseConsumers(record: Record<string, unknown>, topLimit: number): HostCommitRead['consumers'] {
  if (typeof record.processError === 'string' && record.processError) {
    return { ok: false, reason: reasonWith('the process list could not be read', record.processError) }
  }

  const rows = Array.isArray(record.processes) ? record.processes : []

  const top = rankCommitConsumers(
    rows.map(row => ({ name: (row as Record<string, unknown> | null)?.n, privateBytes: (row as Record<string, unknown> | null)?.b })),
    topLimit
  )

  return top.length > 0 ? { ok: true, top } : { ok: false, reason: 'no per-process private commit in the reading' }
}

/**
 * The read itself. Commit and consumers are read in separate try blocks so either can fail alone, the reader's own
 * process is left out of the consumers, a failure reports only its exception type name (never the message), and the
 * JSON goes out as UTF-8 bytes on stdout (setting the console encoding would throw: a CREATE_NO_WINDOW process has no
 * console).
 */
export const HOST_COMMIT_SCRIPT = [
  "$ErrorActionPreference = 'Stop'",
  "$ProgressPreference = 'SilentlyContinue'",
  '$reading = [ordered]@{ committed = $null; limit = $null; commitError = $null; processes = $null; processError = $null }',
  'try {',
  '  $memory = Get-CimInstance -ClassName Win32_PerfRawData_PerfOS_Memory -Property CommittedBytes, CommitLimit',
  "  if (-not $memory) { throw 'Win32_PerfRawData_PerfOS_Memory returned no instance' }",
  '  $reading.committed = [uint64]$memory.CommittedBytes',
  '  $reading.limit = [uint64]$memory.CommitLimit',
  '} catch {',
  '  $reading.commitError = $_.Exception.GetType().Name',
  '}',
  'try {',
  '  $reading.processes = @(Get-Process | Where-Object { $_.Id -ne $PID } | ForEach-Object {',
  '    [ordered]@{ n = $_.ProcessName; b = [int64]$_.PrivateMemorySize64 }',
  '  })',
  '} catch {',
  '  $reading.processError = $_.Exception.GetType().Name',
  '}',
  '$json = ConvertTo-Json -InputObject $reading -Compress -Depth 4',
  '$bytes = [System.Text.Encoding]::UTF8.GetBytes($json)',
  '$stdout = [Console]::OpenStandardOutput()',
  '$stdout.Write($bytes, 0, $bytes.Length)',
  '$stdout.Flush()'
].join('\n')

/**
 * Windows PowerShell 5.1 by absolute path under %SystemRoot% (or %windir%), as bootstrap-runner prefers. Unlike
 * bootstrap-runner, no PATH lookup and no bare name: without an absolute drive-rooted Windows directory there is no
 * command (null), and the read is reported unavailable instead of running whatever `powershell.exe` resolves to.
 */
export function hostCommitCommand(
  env: Record<string, string | undefined> = process.env
): { file: string; args: string[] } | null {
  const root = [env.SystemRoot, env.windir].find(value => typeof value === 'string' && /^[A-Za-z]:[\\/]/.test(value))

  if (!root) {
    return null
  }

  const file = path.win32.join(root, 'System32', 'WindowsPowerShell', 'v1.0', 'powershell.exe')
  const encoded = Buffer.from(HOST_COMMIT_SCRIPT, 'utf16le').toString('base64')

  return { file, args: ['-NoLogo', '-NoProfile', '-NonInteractive', '-WindowStyle', 'Hidden', '-EncodedCommand', encoded] }
}

export type HostCommitExecFile = (
  file: string,
  args: string[],
  options: object,
  callback: (error: Error | null, stdout: unknown, stderr: unknown) => void
) => { killed?: boolean; stdin?: { end?: () => void } | null } | null | undefined

/**
 * One hidden read. Never rejects: a failed, timed-out, cancelled or unstartable read resolves as unavailable with a
 * fixed reason. Aborting `signal` kills the reader (execFile's own signal option).
 */
export function readHostCommitViaPowerShell(deps: {
  execFile: HostCommitExecFile
  env?: Record<string, string | undefined>
  timeoutMs?: number
  signal?: AbortSignal
}): Promise<HostCommitRead> {
  const command = hostCommitCommand(deps.env)

  if (!command) {
    return Promise.resolve(unavailableHostCommitRead(POWERSHELL_NOT_LOCATED))
  }

  const timeout = deps.timeoutMs ?? HOST_COMMIT_POLICY.readTimeoutMs
  const options = { encoding: 'utf8', maxBuffer: 4 * 1024 * 1024, timeout, ...(deps.signal ? { signal: deps.signal } : {}) }

  return new Promise<HostCommitRead>(resolve => {
    try {
      const child = deps.execFile(
        command.file,
        command.args,
        // The reader only ever runs on Windows (the monitor is off elsewhere), so hide it unconditionally.
        hiddenWindowsChildOptions(options, true),
        (error, stdout) => {
          if (error || child?.killed) {
            resolve(unavailableHostCommitRead(describeReadFailure(error, Boolean(child?.killed), timeout)))

            return
          }

          resolve(parseHostCommitOutput(String(stdout ?? '')))
        }
      )

      child?.stdin?.end?.()
    } catch (error) {
      resolve(unavailableHostCommitRead(reasonWith('could not start the commit reader', errorCode(error))))
    }
  })
}

/**
 * A fixed reason for how execFile ended the read. Error codes are checked before `killed`, because execFile also kills
 * the child for maxBuffer and abort, and only a kill with no code is the timeout. Neither execFile's message (the whole
 * command line) nor stderr (free OS text) is used.
 */
function describeReadFailure(error: Error | null, childKilled: boolean, timeout: number): string {
  const failure = (error ?? {}) as { code?: unknown; killed?: boolean; name?: unknown; signal?: unknown }

  if (failure.code === 'ABORT_ERR' || failure.name === 'AbortError') {
    return 'the commit read was cancelled'
  }

  if (failure.code === 'ERR_CHILD_PROCESS_STDIO_MAXBUFFER') {
    return 'the commit reader printed too much output'
  }

  if (typeof failure.code === 'string') {
    return reasonWith('could not run powershell.exe', failure.code)
  }

  if (failure.killed || childKilled) {
    return `powershell.exe timed out after ${timeout} ms`
  }

  if (failure.code === null || failure.code === undefined) {
    if (safeToken(failure.signal)) {
      return reasonWith('powershell.exe was stopped', failure.signal)
    }
  }

  return `powershell.exe exited with code ${safeToken(failure.code) ?? 'unknown'}`
}

export const monotonicNow = () => performance.now()

export interface HostCommitMonitorDeps {
  supported: boolean
  /** One read; aborting the signal must end it (the production reader kills its PowerShell). */
  read: (signal: AbortSignal) => Promise<HostCommitRead>
  /** Monotonic ms: a wall-clock jump must not stretch or shrink a run. */
  now: () => number
  setTimer: (callback: () => void, ms: number) => unknown
  clearTimer: (timer: unknown) => void
  publish: (state: HostCommitPressureState) => void
}

/**
 * Background polling with one read in flight at a time. Each read is folded into the state, the next read is
 * scheduled from the result (nextPollDelayMs, counted from when the read finished), then the state is published; a
 * publish that throws cannot stop the polling. stop() ends polling, aborts the read in flight and drops its result.
 */
export function createHostCommitPressureMonitor(deps: HostCommitMonitorDeps) {
  let state = initialHostCommitState(deps.supported)
  let timer: unknown = null
  let inFlight: Promise<void> | null = null
  let reading: AbortController | null = null
  let running = false
  let stopped = false

  const schedule = (ms: number) => {
    if (!running) {
      return
    }

    if (timer !== null) {
      deps.clearTimer(timer)
    }

    timer = deps.setTimer(() => {
      timer = null
      void pollNow()
    }, ms)
  }

  const poll = async () => {
    const controller = new AbortController()
    let read: HostCommitRead

    reading = controller

    try {
      read = await deps.read(controller.signal)
    } catch (error) {
      read = unavailableHostCommitRead(reasonWith('the commit read failed', errorCode(error)))
    } finally {
      if (reading === controller) {
        reading = null
      }
    }

    if (stopped) {
      return
    }

    state = reduceHostCommitRead(state, read, deps.now())
    schedule(nextPollDelayMs(state))

    try {
      deps.publish(state)
    } catch {
      // A window that cannot take the state (closing, destroyed) must not end the monitoring; the next read retries.
    }
  }

  function pollNow(): Promise<void> {
    if (!deps.supported || stopped) {
      return Promise.resolve()
    }

    if (!inFlight) {
      inFlight = poll().finally(() => {
        inFlight = null
      })
    }

    return inFlight
  }

  return {
    start() {
      if (!deps.supported || running || stopped) {
        return
      }

      running = true
      schedule(HOST_COMMIT_POLICY.firstPollDelayMs)
    },
    stop() {
      stopped = true
      running = false

      if (timer !== null) {
        deps.clearTimer(timer)
        timer = null
      }

      // Quitting must not leave a hidden powershell.exe behind: end the read in flight.
      reading?.abort()
      reading = null
    },
    state: () => state,
    pollNow
  }
}
