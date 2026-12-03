import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import vm from 'node:vm'

import ts from 'typescript'
import { describe, expect, it, vi } from 'vitest'

import {
  type BackendRestartControlDeps,
  type BackendRestartResult,
  type BackendRestartUi,
  createBackendRestartControl,
  type RestartConfirmOptions,
  type RestartResultMessage
} from './backend-restart-control'
import {
  createReopenCursorStore,
  createRestartReopenCursor,
  MAX_REOPEN_RESUMES,
  resumeFromCursor,
  resumeHaltedQueue,
  settleLaunchReopenStatus
} from './reopen-cursor'
import { createReopenQueue, type ReopenStep } from './reopen-queue'

// Q7 "Restart Backend" and "Reopen Saved Session Windows", as main.ts wires them (Batch H):
// - H1: a restart waits only for a reopen that is RUNNING. A remainder parked for "Retry remaining windows" does not
//   block it, because Restart Backend is the way to recover. The restart reopens every saved window itself, so it drops
//   that remainder when it stops the backend, and a later Retry does not walk those windows again.
// - H2: the restart's own reopen is on the durable reopen cursor. Every saved window it read is saved there before the
//   backend stops, and each one leaves only once it is verified; a window that fails stays for Retry.
// main.ts cannot be imported here (it registers IPC handlers and reads app paths when it loads). So this parses main.ts,
// takes the deps it hands createBackendRestartControl and its `restartReopenCursor`, compiled to plain JS, and runs them
// against a real reopen queue, a real cursor store over an in-memory file, and the real control.

const here = path.dirname(fileURLToPath(import.meta.url))
const mainPath = path.join(here, 'main.ts')

const main = ts.createSourceFile(
  mainPath,
  fs.readFileSync(mainPath, 'utf8'),
  ts.ScriptTarget.Latest,
  true,
  ts.ScriptKind.TS
)

// Every node of main.ts that `match` accepts. Parsed: a comment or a string that only mentions a name never matches.
function findAll<T extends ts.Node>(match: (node: ts.Node) => node is T): T[] {
  const found: T[] = []

  const visit = (node: ts.Node) => {
    if (match(node)) {
      found.push(node)
    }

    ts.forEachChild(node, visit)
  }

  visit(main)

  return found
}

// The plain JS a main.ts expression compiles to: its types, and `as const`, dropped.
const compiled = (node: ts.Node) =>
  ts.transpileModule(`(${node.getText(main)})`, { compilerOptions: { target: ts.ScriptTarget.ES2022 } }).outputText

// One dep of main.ts's createBackendRestartControl call, compiled.
function wiredDep(name: string): string {
  const calls = findAll(
    (node): node is ts.CallExpression =>
      ts.isCallExpression(node) &&
      ts.isIdentifier(node.expression) &&
      node.expression.text === 'createBackendRestartControl'
  )

  const deps = calls.length === 1 ? calls[0].arguments[0] : undefined

  if (!deps || !ts.isObjectLiteralExpression(deps)) {
    throw new Error(
      `main.ts should call createBackendRestartControl once, with an object of deps (calls: ${calls.length})`
    )
  }

  const found = deps.properties.filter(
    property => property.name !== undefined && ts.isIdentifier(property.name) && property.name.text === name
  )

  if (found.length !== 1 || !ts.isPropertyAssignment(found[0])) {
    throw new Error(`main.ts's restart control deps should have exactly one "${name}: value" (found ${found.length})`)
  }

  return compiled(found[0].initializer)
}

// main.ts's `const restartReopenCursor = …`, compiled, when main.ts declares one.
function restartReopenCursorDeclaration(): null | string {
  const found = findAll(
    (node): node is ts.VariableDeclaration =>
      ts.isVariableDeclaration(node) && ts.isIdentifier(node.name) && node.name.text === 'restartReopenCursor'
  )

  if (found.length > 1) {
    throw new Error(`main.ts declares restartReopenCursor ${found.length} times`)
  }

  const initializer = found[0]?.initializer

  return initializer ? compiled(initializer) : null
}

type SavedEntry = { sessionId: string; windowId: string }

const windows: SavedEntry[] = ['w1', 'w2', 'w3'].map(windowId => ({ sessionId: `session-${windowId}`, windowId }))
const notReady: ReopenStep = { ok: false, profile: null, reason: 'not ready' }
const cursorText = (pending: string[], resumes = 0) => JSON.stringify({ version: 1, pending, resumes })

// main.ts's world for those deps: a real reopen queue over a real cursor store whose file is in memory, the saved
// layout, and stand-ins for the backend teardown and the per-window opener that note what the cursor file held when
// each one ran.
function wiredRestart(
  options: {
    cursor?: string
    forgotten?: string[]
    // The queue's own opener holds each window until releaseQueue(), or fails each window named here once.
    holdQueue?: boolean
    queueFails?: string[]
    // Restart Backend's opener (main.ts runReopenEntry): each window is verified unless named here.
    restartSteps?: Record<string, ReopenStep>
  } = {}
) {
  let file: null | string = options.cursor ?? null
  const onDisk = () => (file === null ? null : JSON.parse(file))
  const logs: string[] = []
  const rememberLog = (line: string) => void logs.push(line)

  const reopenCursor = createReopenCursorStore(
    {
      read: () => file,
      write: text => {
        file = text
      },
      remove: () => {
        file = null
      }
    },
    rememberLog
  )

  const forgotten = new Set(options.forgotten ?? [])
  const savedWindowLayout = { isForgotten: (windowId: string) => forgotten.has(windowId) }
  const queueFails = new Set(options.queueFails ?? [])
  const held: (() => void)[] = []

  const reopenQueue = createReopenQueue<SavedEntry>({
    runEntry: async entry => {
      if (options.holdQueue) {
        await new Promise<void>(resolve => held.push(resolve))
      }

      return queueFails.delete(entry.windowId) ? notReady : { ok: true }
    },
    onHalt: () => undefined,
    isForgotten: windowId => savedWindowLayout.isForgotten(windowId),
    onProgress: windowIds => reopenCursor.track(windowIds)
  })

  const atStop: { cursor: unknown; haltedIds: string[] }[] = []
  const atOpen: { cursor: unknown; windowId: string }[] = []

  const recycleOwnedBackendFor = vi.fn(async (_profile: string) => {
    atStop.push({ cursor: onDisk(), haltedIds: reopenQueue.haltedIds })
  })

  const runReopenEntry = vi.fn(async (entry: SavedEntry): Promise<ReopenStep> => {
    atOpen.push({ cursor: onDisk(), windowId: entry.windowId })

    return options.restartSteps?.[entry.windowId] ?? { ok: true }
  })

  const context = vm.createContext({
    Promise,
    createRestartReopenCursor,
    readSessionWindowsState: () => windows.map(entry => ({ ...entry })),
    recycleOwnedBackendFor,
    rememberLog,
    reopenCursor,
    reopenQueue,
    runReopenEntry,
    savedWindowLayout
  })

  const declaration = restartReopenCursorDeclaration()

  if (declaration !== null) {
    context.restartReopenCursor = vm.runInContext(declaration, context)
  }

  const wired = (name: string) => vm.runInContext(wiredDep(name), context)

  const deps = {
    activeWork: () => ({ count: 0, titles: [] }),
    target: () => ({ profile: 'default', supported: true }),
    isMac: false,
    reopenInProgress: wired('reopenInProgress') as () => boolean,
    readSavedWindows: wired('readSavedWindows') as () => SavedEntry[],
    writeRecord: vi.fn(async (_text: string) => undefined),
    recycle: wired('recycle') as () => Promise<unknown>,
    waitForReady: vi.fn(async (_signal: AbortSignal) => true),
    runEntry: wired('runEntry') as (entry: SavedEntry) => Promise<ReopenStep>,
    setTimer: (fire: () => void, ms: number) => ({ fire, ms }),
    clearTimer: () => undefined
  } satisfies BackendRestartControlDeps<SavedEntry>

  const ui = {
    confirm: vi.fn(async (_options: RestartConfirmOptions) => 0),
    inform: vi.fn((_message: RestartResultMessage) => undefined)
  } satisfies BackendRestartUi

  return {
    atOpen,
    atStop,
    control: createBackendRestartControl(deps),
    deps,
    logs,
    onDisk,
    recycleOwnedBackendFor,
    reopenCursor,
    reopenQueue,
    runReopenEntry,
    ui,
    // Lets a held queue run to its end.
    async releaseQueue() {
      for (let turn = 0; turn < 50 && reopenQueue.isActive; turn += 1) {
        held.shift()?.()
        await new Promise(resolve => setTimeout(resolve, 0))
      }
    }
  }
}

describe('Restart Backend and the reopen queue, as main.ts wires them (Q7, Q8; Batch H)', () => {
  it('H1: a remainder parked for Retry does not block a restart; the restart drops it as it stops the backend, so a later Retry walks none of it', async () => {
    const w = wiredRestart({ queueFails: ['w2'] })

    w.reopenCursor.begin(0)
    await w.reopenQueue.reopen(windows)

    // The run halted at w2: nothing is running, and w2 and w3 are parked for "Retry remaining windows".
    expect(w.reopenQueue.isActive).toBe(false)
    expect(w.reopenQueue.haltedIds).toEqual(['w2', 'w3'])
    expect(w.onDisk()).toEqual({ version: 1, pending: ['w2', 'w3'], resumes: 0 })

    const result = await w.control.request(w.ui)

    expect.soft(w.ui.confirm).toHaveBeenCalledTimes(1)
    expect.soft(w.atStop).toEqual([{ cursor: { version: 1, pending: ['w1', 'w2', 'w3'], resumes: 0 }, haltedIds: [] }])
    expect.soft(w.runReopenEntry.mock.calls.map(([entry]) => entry.windowId)).toEqual(['w1', 'w2', 'w3'])
    expect(result).toMatchObject({ kind: 'restarted', restored: 3, total: 3 })
    expect(w.reopenQueue.haltedIds).toEqual([])
    expect(w.onDisk()).toBeNull()
    await expect(w.reopenQueue.resume()).resolves.toEqual({ ok: false, error: 'nothing to resume' })
  })

  it('H1: a reopen that halts while the confirm is open does not block the restart either', async () => {
    const w = wiredRestart({ queueFails: ['w2'] })

    // "Reopen Saved Session Windows" runs from another window while this confirm is open, and halts at w2.
    w.ui.confirm.mockImplementationOnce(async () => {
      w.reopenCursor.begin(0)
      await w.reopenQueue.reopen(windows)

      return 0
    })

    const result = await w.control.request(w.ui)

    expect.soft(w.atStop).toEqual([{ cursor: { version: 1, pending: ['w1', 'w2', 'w3'], resumes: 0 }, haltedIds: [] }])
    expect(result).toMatchObject({ kind: 'restarted', restored: 3, total: 3 })
    expect(w.reopenQueue.haltedIds).toEqual([])
  })

  it('a cancelled restart keeps the parked remainder and its cursor', async () => {
    const w = wiredRestart({ queueFails: ['w2'] })

    w.reopenCursor.begin(0)
    await w.reopenQueue.reopen(windows)
    w.ui.confirm.mockResolvedValueOnce(1)

    await expect(w.control.request(w.ui)).resolves.toEqual({ kind: 'cancelled' })
    expect(w.recycleOwnedBackendFor).not.toHaveBeenCalled()
    expect(w.reopenQueue.haltedIds).toEqual(['w2', 'w3'])
    expect(w.onDisk()).toEqual({ version: 1, pending: ['w2', 'w3'], resumes: 0 })
  })

  it('a restart that ends before it stops the backend writes no cursor: one saved earlier stays as it was', async () => {
    const w = wiredRestart({ cursor: cursorText(['w3'], 1) })

    w.deps.writeRecord.mockRejectedValueOnce(new Error('EACCES: permission denied'))

    await expect(w.control.request(w.ui)).resolves.toMatchObject({ kind: 'not-recorded' })
    expect(w.recycleOwnedBackendFor).not.toHaveBeenCalled()
    expect(w.onDisk()).toEqual({ version: 1, pending: ['w3'], resumes: 1 })
  })

  it('still refuses while a reopen is running, before the confirm and after it', async () => {
    const before = wiredRestart({ holdQueue: true })

    before.reopenCursor.begin(0)
    const running = before.reopenQueue.reopen(windows)

    expect(before.reopenQueue.isActive).toBe(true)
    await expect(before.control.request(before.ui)).resolves.toEqual({ kind: 'reopen-running' })
    expect(before.ui.confirm).not.toHaveBeenCalled()
    expect(before.recycleOwnedBackendFor).not.toHaveBeenCalled()
    await before.releaseQueue()
    await running

    const after = wiredRestart({ holdQueue: true })
    let started: Promise<void> = Promise.resolve()

    // "Reopen Saved Session Windows" starts from another window while this confirm is open, and is still running.
    after.ui.confirm.mockImplementationOnce(async () => {
      after.reopenCursor.begin(0)
      started = after.reopenQueue.reopen(windows)

      return 0
    })

    await expect(after.control.request(after.ui)).resolves.toEqual({ kind: 'reopen-running' })
    expect(after.recycleOwnedBackendFor).not.toHaveBeenCalled()
    expect(after.runReopenEntry).not.toHaveBeenCalled()
    await after.releaseQueue()
    await started
  })

  it('still restarts when nothing is reopening and nothing is parked', async () => {
    const w = wiredRestart()

    await expect(w.control.request(w.ui)).resolves.toMatchObject({ kind: 'restarted', restored: 3, total: 3 })
    expect(w.recycleOwnedBackendFor).toHaveBeenCalledTimes(1)
    expect(w.onDisk()).toBeNull()
  })

  it('H2: every saved window is on the reopen cursor before the backend stops; each leaves it only once verified, and one that fails stays for Retry', async () => {
    const w = wiredRestart({ restartSteps: { w2: notReady } })

    const result = await w.control.request(w.ui)

    expect.soft(w.atStop.map(stop => stop.cursor)).toEqual([{ version: 1, pending: ['w1', 'w2', 'w3'], resumes: 0 }])
    // What a crash as each window opens would leave on disk.
    expect.soft(w.atOpen).toEqual([
      { cursor: { version: 1, pending: ['w1', 'w2', 'w3'], resumes: 0 }, windowId: 'w1' },
      { cursor: { version: 1, pending: ['w2', 'w3'], resumes: 0 }, windowId: 'w2' },
      { cursor: { version: 1, pending: ['w2', 'w3'], resumes: 0 }, windowId: 'w3' }
    ])
    expect.soft(w.runReopenEntry.mock.calls.map(([entry]) => entry)).toEqual(windows)
    expect(result).toMatchObject({ kind: 'restarted', restored: 2, skipped: ['w2'], total: 3 })
    expect(w.onDisk()).toEqual({ version: 1, pending: ['w2'], resumes: 0 })
  })

  it('H2: a backend that does not come back leaves every saved window on the cursor for Retry', async () => {
    const w = wiredRestart()

    w.deps.waitForReady.mockResolvedValueOnce(false)

    await expect(w.control.request(w.ui)).resolves.toMatchObject({ kind: 'not-ready' })
    expect(w.runReopenEntry).not.toHaveBeenCalled()
    expect(w.onDisk()).toEqual({ version: 1, pending: ['w1', 'w2', 'w3'], resumes: 0 })
  })

  it('H2: a forgotten window is skipped by the restart and never written to its cursor', async () => {
    const w = wiredRestart({ forgotten: ['w2'] })

    const result = await w.control.request(w.ui)

    expect.soft(w.atStop.map(stop => stop.cursor)).toEqual([{ version: 1, pending: ['w1', 'w3'], resumes: 0 }])
    expect(w.runReopenEntry.mock.calls.map(([entry]) => entry.windowId)).toEqual(['w1', 'w3'])
    expect(result).toMatchObject({ kind: 'restarted', restored: 2, total: 2 })
    expect(w.onDisk()).toBeNull()
  })
})

// Batch J, R-H2-3 (Q7 finding 2, its concurrency half). Restart Backend reopens the saved windows itself, one at a time,
// outside the reopen queue (backend-restart-command.ts). A "Reopen saved session windows" or a "Retry remaining windows"
// started meanwhile ran beside it as a second loop. These tests compile from main.ts, and run against the real control,
// queue and cursor store:
// - its reopen queue and its two commands;
// - their IPC handlers and the launch offer;
// - requestBackendRestart and backendRestartUi.
// runReopenEntry, which the queue and the restart share as in main.ts, holds every open until the test settles it, so
// the test sees how many windows open at once.

// What main.ts answers a Reopen or a Retry while a restart reopens the saved windows.
const RESTART_REOPENING =
  'A backend restart is under way, and it reopens the saved windows itself. Try again once it has finished.'

// Defines main.ts's own top-level `function name` or `const name = …` in `context`, compiled. Returns false when main.ts
// declares no such name and it is optional.
function defineFromMain(context: vm.Context, name: string, optional = false): boolean {
  const found: (ts.FunctionDeclaration | ts.VariableDeclaration)[] = []

  for (const statement of main.statements) {
    if (ts.isFunctionDeclaration(statement) && statement.name?.text === name) {
      found.push(statement)
    }

    if (ts.isVariableStatement(statement)) {
      found.push(
        ...statement.declarationList.declarations.filter(
          declaration => ts.isIdentifier(declaration.name) && declaration.name.text === name
        )
      )
    }
  }

  if (found.length > 1 || (found.length === 0 && !optional)) {
    throw new Error(`main.ts should declare ${name} once at the top level (found ${found.length})`)
  }

  const [node] = found

  if (!node) {
    return false
  }

  if (ts.isFunctionDeclaration(node)) {
    // Run as a statement, which defines the function in the context.
    vm.runInContext(
      ts.transpileModule(node.getText(main), { compilerOptions: { target: ts.ScriptTarget.ES2022 } }).outputText,
      context
    )
  } else if (node.initializer) {
    context[name] = vm.runInContext(compiled(node.initializer), context)
  }

  return true
}

// The handler main.ts registers for `channel` with ipcMain.handle, compiled.
function ipcHandler(channel: string): string {
  const calls = findAll(
    (node): node is ts.CallExpression =>
      ts.isCallExpression(node) &&
      ts.isPropertyAccessExpression(node.expression) &&
      ts.isIdentifier(node.expression.expression) &&
      node.expression.expression.text === 'ipcMain' &&
      node.expression.name.text === 'handle' &&
      node.arguments.length === 2 &&
      ts.isStringLiteral(node.arguments[0]) &&
      node.arguments[0].text === channel
  )

  if (calls.length !== 1) {
    throw new Error(`main.ts should register ${channel} once with ipcMain.handle (found ${calls.length})`)
  }

  return compiled(calls[0].arguments[1])
}

// main.ts runReopenEntry, shared by the reopen queue and the restart. Every open is held until the test settles it, and
// the most opens in flight at once is noted: more than one means windows opening side by side.
function heldOpener() {
  const opened: string[] = []
  const held: { settle: (step: ReopenStep) => void; windowId: string }[] = []
  let inFlight = 0
  let mostAtOnce = 0

  const runReopenEntry = vi.fn(
    (entry: SavedEntry) =>
      new Promise<ReopenStep>(resolve => {
        opened.push(entry.windowId)
        inFlight += 1
        mostAtOnce = Math.max(mostAtOnce, inFlight)
        held.push({
          windowId: entry.windowId,
          settle: step => {
            inFlight -= 1
            resolve(step)
          }
        })
      })
  )

  return {
    opened,
    runReopenEntry,
    mostAtOnce: () => mostAtOnce,
    /** The windows being opened right now, oldest first. */
    opening: () => held.map(open => open.windowId),
    /** Settles the oldest open in flight, or the oldest open of `windowId`. */
    settle(step: ReopenStep = { ok: true }, windowId?: string) {
      const index = windowId === undefined ? 0 : held.findIndex(open => open.windowId === windowId)
      const [open] = index < 0 ? [] : held.splice(index, 1)

      if (!open) {
        throw new Error(`no open of ${windowId ?? 'any window'} is in flight`)
      }

      open.settle(step)
    }
  }
}

// Lets pending promises and 0 ms timers (the queue's settle between windows) run.
async function turns(count = 3) {
  for (let turn = 0; turn < count; turn += 1) {
    await new Promise(resolve => setTimeout(resolve, 0))
  }
}

type Reply = { error?: string; max?: number; ok: boolean; reason?: string }

// main.ts's reopen commands and Restart Backend, compiled from main.ts, over a cursor file in memory and the saved
// windows w1, w2 and w3.
function wiredMain(options: { cursor?: string; holdInforms?: boolean } = {}) {
  let file: null | string = options.cursor ?? null
  const onDisk = () => (file === null ? null : JSON.parse(file))
  const logs: string[] = []
  const rememberLog = (line: string) => void logs.push(line)

  const reopenCursor = createReopenCursorStore(
    {
      read: () => file,
      write: text => {
        file = text
      },
      remove: () => {
        file = null
      }
    },
    rememberLog
  )

  const forgotten = new Set<string>()
  const savedWindowLayout = { isForgotten: (windowId: string) => forgotten.has(windowId) }
  const opener = heldOpener()
  const halts: unknown[] = []
  const informs: string[] = []
  const heldInforms: (() => void)[] = []
  const timers: { cleared: boolean; fire: () => void; ms: number }[] = []
  const mainSender = { id: 'main window' }
  let confirmAnswer = 0

  // Electron's dialog, behind main.ts backendRestartUi. The confirm answers confirmAnswer. A result dialog is noted,
  // and with holdInforms it stays open until closeInforms().
  const dialog = {
    showMessageBox: (...args: unknown[]) => {
      const box = args[args.length - 1] as { buttons: string[]; message: string }

      if (box.buttons.includes('Cancel')) {
        return Promise.resolve({ response: confirmAnswer })
      }

      informs.push(box.message)

      return options.holdInforms
        ? new Promise(resolve => heldInforms.push(() => resolve({ response: 0 })))
        : Promise.resolve({ response: 0 })
    }
  }

  const recycleOwnedBackendFor = vi.fn(async (_profile: string): Promise<unknown> => undefined)

  const context = vm.createContext({
    Promise,
    REOPEN_WINDOW_SETTLE_MS: 0,
    setTimeout,
    createReopenQueue,
    createRestartReopenCursor,
    dialog,
    loadSessionWindowsState: () => ({ entries: windows.map(entry => ({ ...entry })) }),
    mainWindow: { isDestroyed: () => false, webContents: mainSender },
    notifyReopenHalted: (halt: unknown) => void halts.push(halt),
    readSessionWindowsState: () => windows.map(entry => ({ ...entry })),
    recycleOwnedBackendFor,
    rememberLog,
    reopenCursor,
    resumeFromCursor,
    resumeHaltedQueue,
    runReopenEntry: opener.runReopenEntry,
    savedWindowLayout,
    settleLaunchReopenStatus
  })

  defineFromMain(context, 'reopenQueue')
  defineFromMain(context, 'restartReopenCursor')
  defineFromMain(context, 'RESTART_REOPENING', true)

  for (const name of [
    'reopenSessionWindows',
    'resumeReopenSessionWindows',
    'backendRestartUi',
    'requestBackendRestart'
  ]) {
    defineFromMain(context, name)
  }

  const wired = (name: string) => vm.runInContext(wiredDep(name), context)
  let target: ReturnType<BackendRestartControlDeps<SavedEntry>['target']> = { profile: 'default', supported: true }

  const deps = {
    activeWork: () => ({ count: 0, titles: [] }),
    target: () => target,
    isMac: false,
    reopenInProgress: wired('reopenInProgress') as () => boolean,
    readSavedWindows: wired('readSavedWindows') as () => SavedEntry[],
    writeRecord: vi.fn(async (_text: string) => undefined),
    recycle: wired('recycle') as () => Promise<unknown>,
    waitForReady: vi.fn(async (_signal: AbortSignal) => true),
    runEntry: wired('runEntry') as (entry: SavedEntry) => Promise<ReopenStep>,
    describeWindow: vi.fn((entry: SavedEntry) => entry.windowId),
    setTimer: (fire: () => void, ms: number) => {
      const timer = { cleared: false, fire, ms }

      timers.push(timer)

      return timer
    },
    clearTimer: (handle: unknown) => {
      ;(handle as { cleared: boolean }).cleared = true
    }
  } satisfies BackendRestartControlDeps<SavedEntry>

  context.backendRestartControl = createBackendRestartControl(deps)

  const reopenHandler = vm.runInContext(ipcHandler('hermes:window:reopenSessionWindows'), context)
  const resumeHandler = vm.runInContext(ipcHandler('hermes:window:resumeReopenSessionWindows'), context)
  const pendingHandler = vm.runInContext(ipcHandler('hermes:window:pendingSessionReopen'), context)

  return {
    deps,
    halts,
    informs,
    logs,
    onDisk,
    opener,
    recycleOwnedBackendFor,
    timers,
    queue: () => context.reopenQueue as { haltedIds: string[]; isActive: boolean },
    answerConfirm(answer: number) {
      confirmAnswer = answer
    },
    closeInforms() {
      heldInforms.splice(0).forEach(close => close())
    },
    unsupported(reason: string) {
      target = { reason, supported: false }
    },
    // "Close and Forget This Window" (main.ts forgetAndCloseWindow), less closing the window itself.
    forget(windowId: string) {
      forgotten.add(windowId)
      context.reopenQueue.forget(windowId)
      reopenCursor.forget(windowId)
    },
    /** The command palette's "Reopen saved session windows": hermes:window:reopenSessionWindows. */
    reopen: () => reopenHandler() as Promise<Reply>,
    /** The Window menu's "Reopen Saved Session Windows" (macOS) calls main.ts reopenSessionWindows itself. */
    reopenFromMenu: () => context.reopenSessionWindows() as Promise<void>,
    /** "Retry remaining windows": hermes:window:resumeReopenSessionWindows. */
    retry: () => resumeHandler() as Promise<Reply>,
    /** The main window's launch offer: hermes:window:pendingSessionReopen. */
    pending: () => pendingHandler({ sender: mainSender }) as unknown,
    /** Restart Backend, from the command palette or the Window menu: main.ts requestBackendRestart. */
    restart: () => context.requestBackendRestart(undefined) as Promise<BackendRestartResult>
  }
}

type WiredMain = ReturnType<typeof wiredMain>

// Settles every window as it opens (`steps` names the ones that fail), until nothing opens any more.
async function openAll(w: WiredMain, steps: Record<string, ReopenStep> = {}) {
  let quiet = 0

  for (let turn = 0; turn < 200 && quiet < 3; turn += 1) {
    await turns(1)
    const [next] = w.opener.opening()

    if (next === undefined) {
      quiet += 1
    } else {
      quiet = 0
      w.opener.settle(steps[next] ?? { ok: true })
    }
  }

  if (quiet < 3) {
    throw new Error('windows kept opening')
  }
}

describe('J: a Reopen or a Retry while Restart Backend reopens the saved windows (R-H2-3)', () => {
  it('J: "Reopen saved session windows" is turned away while the restart reopens, and says why: no second loop opens a window beside it', async () => {
    const w = wiredMain()
    const restart = w.restart()

    await turns()
    expect(w.opener.opening()).toEqual(['w1'])

    const reply = await w.reopen()

    expect.soft(w.opener.opening()).toEqual(['w1'])
    expect.soft(w.opener.mostAtOnce()).toBe(1)
    expect(reply).toEqual({ ok: false, error: RESTART_REOPENING })

    await openAll(w)
    await expect(restart).resolves.toMatchObject({ kind: 'restarted', restored: 3, total: 3 })
    expect(w.opener.opened).toEqual(['w1', 'w2', 'w3'])
  })

  it('J: "Retry remaining windows" is turned away while the restart reopens: no second loop, and no retry is used up', async () => {
    const w = wiredMain()
    const restart = w.restart()

    await turns()
    expect(w.onDisk()).toEqual({ version: 1, pending: ['w1', 'w2', 'w3'], resumes: 0 })

    const reply = w.retry()

    await turns()
    expect.soft(w.opener.opening()).toEqual(['w1'])
    expect.soft(w.opener.mostAtOnce()).toBe(1)
    expect.soft(w.onDisk()).toEqual({ version: 1, pending: ['w1', 'w2', 'w3'], resumes: 0 })
    await openAll(w)
    await expect(reply).resolves.toEqual({ ok: false, error: RESTART_REOPENING })
    await expect(restart).resolves.toMatchObject({ kind: 'restarted', restored: 3, total: 3 })
    expect(w.onDisk()).toBeNull()
  })

  it("J: the Window menu's Reopen (macOS) is turned away too: it fails with the reason, which the menu logs, and opens nothing", async () => {
    const w = wiredMain()
    const restart = w.restart()

    await turns()
    const menu = w.reopenFromMenu()

    // Asserted below; this only keeps a rejection from being reported as unhandled before then.
    menu.catch(() => undefined)
    await turns()
    expect.soft(w.opener.mostAtOnce()).toBe(1)
    await openAll(w)
    await expect(menu).rejects.toHaveProperty('message', RESTART_REOPENING)
    await expect(restart).resolves.toMatchObject({ kind: 'restarted', restored: 3, total: 3 })
    expect(w.opener.opened).toEqual(['w1', 'w2', 'w3'])
  })

  it('J: no "Retry remaining windows" is offered while the restart reopens; once it has ended, a window it left is offered again', async () => {
    const w = wiredMain()
    const restart = w.restart()

    await turns()
    expect(w.pending()).toBeNull()

    await openAll(w, { w2: notReady })
    await expect(restart).resolves.toMatchObject({ kind: 'restarted', restored: 2, skipped: ['w2'], total: 3 })
    expect(w.pending()).toEqual({ kind: 'pending', count: 1 })
  })

  it('J: H1 still holds, as a parked remainder does not block Restart Backend; a Retry clicked on that halt notice while the restart reopens is turned away', async () => {
    const w = wiredMain()

    // "Reopen saved session windows" halts at w2: w2 and w3 are parked, and the halt notice offers Retry.
    await expect(w.reopen()).resolves.toEqual({ ok: true })
    await openAll(w, { w2: notReady })
    expect(w.halts).toHaveLength(1)
    expect(w.queue().haltedIds).toEqual(['w2', 'w3'])

    const restart = w.restart()

    await turns()
    expect(w.opener.opening()).toEqual(['w1'])
    expect(w.queue().haltedIds).toEqual([])

    const reply = w.retry()

    await turns()
    expect.soft(w.opener.opening()).toEqual(['w1'])
    expect.soft(w.opener.mostAtOnce()).toBe(1)
    await openAll(w)
    await expect(reply).resolves.toEqual({ ok: false, error: RESTART_REOPENING })
    await expect(restart).resolves.toMatchObject({ kind: 'restarted', restored: 3, total: 3 })
  })

  it('J: the restart stops turning a Reopen away once its result is shown, while that dialog is still open', async () => {
    const w = wiredMain({ holdInforms: true })
    const restart = w.restart()
    let settled = false

    void restart.then(() => {
      settled = true
    })
    await openAll(w)
    expect(w.informs).toEqual(['The backend for profile "default" restarted. Restored 3 of 3 windows.'])
    expect(settled).toBe(false)

    await expect(w.reopen()).resolves.toEqual({ ok: true })
    await openAll(w)
    expect(w.opener.opened).toEqual(['w1', 'w2', 'w3', 'w1', 'w2', 'w3'])
    w.closeInforms()
    await expect(restart).resolves.toMatchObject({ kind: 'restarted', restored: 3, total: 3 })
  })

  it('J: however a restart ends, a Retry and a Reopen run again afterwards: not-recorded, stop-failed, a stop that timed out, not-ready, a window skipped, or a throw with no result shown', async () => {
    const endings: Record<string, { end: (w: WiredMain) => Promise<void>; retry: Reply }> = {
      'not-recorded': {
        end: async w => {
          w.deps.writeRecord.mockRejectedValueOnce(new Error('EACCES: permission denied'))
          await expect(w.restart()).resolves.toMatchObject({ kind: 'not-recorded' })
        },
        retry: { ok: false, reason: 'nothing', error: 'nothing to resume' }
      },
      'stop-failed': {
        end: async w => {
          w.recycleOwnedBackendFor.mockRejectedValueOnce(new Error('teardown failed'))
          await expect(w.restart()).resolves.toMatchObject({ kind: 'stop-failed' })
        },
        retry: { ok: true }
      },
      'a stop that timed out': {
        end: async w => {
          w.recycleOwnedBackendFor.mockReturnValueOnce(new Promise(() => undefined))
          const restart = w.restart()

          await turns()
          w.timers.find(timer => timer.ms === 60_000 && !timer.cleared)?.fire()
          await expect(restart).resolves.toMatchObject({ kind: 'stop-failed' })
        },
        retry: { ok: true }
      },
      'not-ready': {
        end: async w => {
          w.deps.waitForReady.mockResolvedValueOnce(false)
          await expect(w.restart()).resolves.toMatchObject({ kind: 'not-ready' })
        },
        retry: { ok: true }
      },
      'a window skipped': {
        end: async w => {
          const restart = w.restart()

          await openAll(w, { w2: notReady })
          await expect(restart).resolves.toMatchObject({ kind: 'restarted', restored: 2, skipped: ['w2'], total: 3 })
        },
        retry: { ok: true }
      },
      'a throw with no result shown': {
        end: async w => {
          w.deps.describeWindow.mockImplementation(() => {
            throw new Error('describe failed')
          })
          const restart = w.restart()

          // Asserted below; this only keeps the rejection from being reported as unhandled before then.
          restart.catch(() => undefined)
          await openAll(w, { w2: notReady })
          await expect(restart).rejects.toThrow('describe failed')
          expect(w.informs).toEqual([])
        },
        retry: { ok: true }
      }
    }

    for (const [ending, { end, retry }] of Object.entries(endings)) {
      const w = wiredMain()

      await end(w)
      const retried = w.retry()

      await openAll(w)
      await expect(retried, ending).resolves.toEqual(retry)
      await expect(w.reopen(), ending).resolves.toEqual({ ok: true })
      await openAll(w)
      expect(w.opener.mostAtOnce(), ending).toBe(1)
    }
  })

  it('J: a restart turned away before it reads the saved windows never turns a Reopen away: cancelled, unsupported, or refused because a Reopen runs, which a Retry then joins', async () => {
    const cancelled = wiredMain()

    cancelled.answerConfirm(1)
    await expect(cancelled.restart()).resolves.toEqual({ kind: 'cancelled' })
    await expect(cancelled.reopen()).resolves.toEqual({ ok: true })
    await openAll(cancelled)

    const unsupported = wiredMain()

    unsupported.unsupported('A Hermes update is restoring the main backend. Try again once it has finished.')
    await expect(unsupported.restart()).resolves.toMatchObject({ kind: 'unsupported' })
    await expect(unsupported.reopen()).resolves.toEqual({ ok: true })
    await openAll(unsupported)

    // A Reopen runs: the restart is refused, and a Retry joins that Reopen instead of starting a second loop.
    const running = wiredMain()

    await expect(running.reopen()).resolves.toEqual({ ok: true })
    await turns()
    await expect(running.restart()).resolves.toEqual({ kind: 'reopen-running' })
    const joined = running.retry()

    await openAll(running)
    await expect(joined).resolves.toEqual({ ok: true })
    expect(running.opener.opened).toEqual(['w1', 'w2', 'w3'])
    expect(running.opener.mostAtOnce()).toBe(1)
    expect(running.recycleOwnedBackendFor).not.toHaveBeenCalled()
  })

  it("J: a second Restart Backend while one runs is told one is already running, and does not end the first one's turning away of a Reopen", async () => {
    const w = wiredMain()
    const first = w.restart()

    await turns()
    await expect(w.restart()).resolves.toEqual({ kind: 'already-restarting' })
    expect.soft(await w.reopen()).toEqual({ ok: false, error: RESTART_REOPENING })
    expect.soft(w.opener.mostAtOnce()).toBe(1)
    await openAll(w)
    await expect(first).resolves.toMatchObject({ kind: 'restarted', restored: 3, total: 3 })
    await expect(w.reopen()).resolves.toEqual({ ok: true })
    await openAll(w)
  })

  it('J: with no restart under way, a Retry after a relaunch still resumes from the cursor, counted first; at the retry bound it is refused as exhausted and opens nothing', async () => {
    const later = wiredMain({ cursor: cursorText(['w2', 'w3'], 1) })

    expect(later.pending()).toEqual({ kind: 'pending', count: 2 })
    const resumed = later.retry()

    await turns()
    expect(later.onDisk()).toEqual({ version: 1, pending: ['w2', 'w3'], resumes: 2 })
    await openAll(later)
    await expect(resumed).resolves.toEqual({ ok: true })
    expect(later.opener.opened).toEqual(['w2', 'w3'])
    expect(later.onDisk()).toBeNull()

    const spent = wiredMain({ cursor: cursorText(['w2'], MAX_REOPEN_RESUMES) })

    await expect(spent.retry()).resolves.toEqual({
      ok: false,
      reason: 'exhausted',
      max: MAX_REOPEN_RESUMES,
      error: `reopening was retried ${MAX_REOPEN_RESUMES} times; nothing was reopened`
    })
    expect(spent.opener.opened).toEqual([])
    expect(spent.onDisk()).toBeNull()
  })

  it('J: Close and Forget still works while the restart reopens: the forgotten window is skipped and never written back', async () => {
    const w = wiredMain()
    const restart = w.restart()

    await turns()
    w.forget('w3')
    expect(w.onDisk()).toEqual({ version: 1, pending: ['w1', 'w2'], resumes: 0 })
    await openAll(w)
    await expect(restart).resolves.toMatchObject({ kind: 'restarted', restored: 2, total: 2 })
    expect(w.opener.opened).toEqual(['w1', 'w2'])
    expect(w.onDisk()).toBeNull()
  })

  it('J: the 45 s per-window skip-and-continue is unchanged; a Reopen stays turned away until the restart has ended, then runs while the skipped window is still finishing its own open', async () => {
    const w = wiredMain()
    const restart = w.restart()

    await turns()
    w.opener.settle()
    await turns()
    expect(w.opener.opening()).toEqual(['w2'])

    // w2 never reports: the restart's 45 s timer gives up on it, and the restart goes on to w3.
    const unanswered = w.timers.filter(timer => timer.ms === 45_000 && !timer.cleared)

    expect(unanswered).toHaveLength(1)
    unanswered[0].fire()
    await turns()
    expect(w.opener.opening()).toEqual(['w2', 'w3'])
    await expect(w.reopen()).resolves.toEqual({ ok: false, error: RESTART_REOPENING })

    w.opener.settle({ ok: true }, 'w3')
    await expect(restart).resolves.toMatchObject({ kind: 'restarted', restored: 2, skipped: ['w2'], total: 3 })

    // The restart has ended. w2's own open, which the restart no longer waits for, is still in flight.
    expect(w.opener.opening()).toEqual(['w2'])
    await expect(w.reopen()).resolves.toEqual({ ok: true })
    await openAll(w)
  })
})
