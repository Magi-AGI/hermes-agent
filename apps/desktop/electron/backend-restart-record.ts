// The Restart Backend record (Q7C): reads back the file the Restart Backend control writes before it stops anything
// (restartRecordText in backend-restart-control.ts; main.ts writes it to BACKEND_RESTART_RECORD_PATH in userData), so a
// user can see where it is and what it says. Electron-free and read-only: main.ts passes the path it resolved itself and
// readRecordText below. Nothing here writes, reveals or launches anything, and nothing here goes to a renderer.
//
// What leaves the file, and what stays on disk:
// - Leaves: the time, the profile name (null when absent or not one Hermes can show: never guessed), how many chats
//   were mid-turn, how many saved windows and sessions it lists (the dialog shows the windows; sessions is always empty
//   today), and its notes on what it did not capture. The profile and the notes are short, single-line text.
// - Stays: chat titles (they came from every window and profile), window ids and session ids.
//
// The record holds what was reported when a restart was requested. It cannot show that anything stopped, it keeps no
// work, and nothing re-runs it.

import fs from 'node:fs'

const MAX_PROFILE_CHARS = 64
const MAX_NOT_CAPTURED = 8
const MAX_NOTE_CHARS = 200
const MAX_RECORD_BYTES = 1024 * 1024
const READ_TIMEOUT_MS = 5_000
const TIMED_OUT = Symbol('timed out')

/** Why a record that is there could not be read: a class only, never the OS message (it can carry paths and names). */
export type RecordReadFailure = 'busy' | 'io' | 'not-a-file' | 'permission' | 'timeout' | 'too-large'

/** What leaves a version-1 record. */
export interface SafeRestartRecord {
  chatsMidTurn: number
  notCaptured: string[]
  /** The profile the restart targeted, or null when the record does not name one Hermes can show. */
  profile: null | string
  requestedAt: string
  sessions: number
  windows: number
}

/** One of four outcomes, each with the path main resolved: none (ENOENT), unreadable, invalid, or recorded. */
export type BackendRestartRecordReadback =
  | { path: string; status: 'invalid' }
  | { path: string; status: 'none' }
  | { path: string; record: SafeRestartRecord; status: 'recorded' }
  | { path: string; reason: RecordReadFailure; status: 'unreadable' }

type Fields = Record<string, unknown>

const isFields = (value: unknown): value is Fields =>
  typeof value === 'object' && value !== null && !Array.isArray(value)

function failureOf(code: unknown): RecordReadFailure {
  if (code === 'EACCES' || code === 'EPERM') {
    return 'permission'
  }

  if (code === 'EISDIR' || code === 'ENOTFILE') {
    return 'not-a-file'
  }

  if (code === 'EFBIG') {
    return 'too-large'
  }

  return code === 'EBUSY' ? 'busy' : 'io'
}

/** One line of plain text: no control characters, line or paragraph separators, or bidirectional overrides. */
function isPlainLine(text: string): boolean {
  return [...text].every(char => {
    const code = char.codePointAt(0) ?? 0

    return (
      code >= 0x20 &&
      !(code >= 0x7f && code <= 0x9f) &&
      code !== 0x2028 &&
      code !== 0x2029 &&
      !(code >= 0x202a && code <= 0x202e) &&
      !(code >= 0x2066 && code <= 0x2069)
    )
  })
}

/** A profile name Hermes can show, or null: never a guess, and never the current profile standing in for it. */
function profileOf(backend: unknown): null | string {
  const profile = isFields(backend) && typeof backend.profile === 'string' ? backend.profile.trim() : ''

  return profile.length > 0 && profile.length <= MAX_PROFILE_CHARS && isPlainLine(profile) ? profile : null
}

/** A note on what the record did not capture: short, single-line and not blank, since it reaches a native dialog. */
const isNote = (note: unknown): note is string =>
  typeof note === 'string' && note.trim().length > 0 && note.length <= MAX_NOTE_CHARS && isPlainLine(note)

/** The version-1 shape restartRecordText writes, reduced to what leaves it; null for anything else. */
function parseRecord(text: string): null | SafeRestartRecord {
  let value: unknown

  try {
    value = JSON.parse(text)
  } catch {
    return null
  }

  if (!isFields(value) || value.version !== 1) {
    return null
  }

  const { chatsMidTurn, notCaptured, requestedAt, sessions, windows } = value
  // Written by Date#toISOString (RestartRecord.requestedAt is a number in memory). Only that exact form is accepted:
  // Date.parse alone also takes "Jan 1 2026" or "1".
  const at = typeof requestedAt === 'string' ? Date.parse(requestedAt) : Number.NaN
  const count = isFields(chatsMidTurn) ? chatsMidTurn.count : undefined
  const titles = isFields(chatsMidTurn) ? chatsMidTurn.titles : undefined

  if (
    !Number.isFinite(at) ||
    new Date(at).toISOString() !== requestedAt ||
    typeof count !== 'number' ||
    !Number.isInteger(count) ||
    count < 0 ||
    !Array.isArray(titles) ||
    !titles.every(title => typeof title === 'string') ||
    !Array.isArray(sessions) ||
    !sessions.every(isFields) ||
    !Array.isArray(windows) ||
    !windows.every(entry => isFields(entry) && typeof entry.windowId === 'string') ||
    !Array.isArray(notCaptured) ||
    notCaptured.length > MAX_NOT_CAPTURED ||
    !notCaptured.every(isNote)
  ) {
    return null
  }

  return {
    // The quit guard keeps count >= titles; a record that breaks that still never shows fewer chats than titles.
    chatsMidTurn: Math.max(count, titles.length),
    notCaptured: notCaptured.map((note: string) => note.trim()),
    profile: profileOf(value.backend),
    requestedAt: new Date(at).toISOString(),
    sessions: sessions.length,
    windows: windows.length
  }
}

/**
 * Reads the record back. ENOENT is "none" (no restart recorded yet, not an error); any other read error is
 * "unreadable" with a class from its code; a file that reads but is not the version-1 shape is "invalid". Never throws.
 */
export async function readBackendRestartRecord(
  recordPath: string,
  readText: (file: string) => Promise<string>,
  timeoutMs = READ_TIMEOUT_MS
): Promise<BackendRestartRecordReadback> {
  let timer: ReturnType<typeof setTimeout> | undefined
  let text: string | typeof TIMED_OUT

  try {
    text = await Promise.race([
      readText(recordPath),
      new Promise<typeof TIMED_OUT>(resolve => {
        timer = setTimeout(() => resolve(TIMED_OUT), timeoutMs)
      })
    ])
  } catch (error) {
    const code = isFields(error) ? error.code : undefined

    return code === 'ENOENT'
      ? { path: recordPath, status: 'none' }
      : { path: recordPath, reason: failureOf(code), status: 'unreadable' }
  } finally {
    clearTimeout(timer)
  }

  if (text === TIMED_OUT) {
    // The read may still be running; nothing waits for it any longer.
    return { path: recordPath, reason: 'timeout', status: 'unreadable' }
  }

  const record = parseRecord(text)

  return record ? { path: recordPath, record, status: 'recorded' } : { path: recordPath, status: 'invalid' }
}

/**
 * The reader main.ts uses: a regular file of at most MAX_RECORD_BYTES, read as UTF-8. It checks with stat first, so a
 * directory, pipe or device (behind a link or not) is never opened, and a huge file is never read into memory.
 */
export async function readRecordText(file: string): Promise<string> {
  const info = await fs.promises.stat(file)

  if (!info.isFile()) {
    throw Object.assign(new Error('not a regular file'), { code: 'ENOTFILE' })
  }

  if (info.size > MAX_RECORD_BYTES) {
    throw Object.assign(new Error('larger than a restart record can be'), { code: 'EFBIG' })
  }

  return fs.promises.readFile(file, 'utf8')
}

const FAILURE_TEXT: { [K in RecordReadFailure]: string } = {
  busy: 'the file is in use',
  io: 'a read error',
  'not-a-file': 'that path is not a file',
  permission: 'permission was denied',
  timeout: 'reading it took too long',
  'too-large': 'it is larger than a restart record can be'
}

function chatsAnswering(count: number): string {
  if (count === 0) {
    return 'No chats were answering'
  }

  return count === 1 ? '1 chat was answering' : `${count} chats were answering`
}

/** The readback as dialog lines: where the record is, then what it says, or plainly why it cannot be shown. */
export function restartRecordLines(readback: BackendRestartRecordReadback): string[] {
  if (readback.status === 'none') {
    return [
      'There is no backend restart record right now.',
      `Hermes writes one here before a restart stops anything: ${readback.path}`
    ]
  }

  if (readback.status === 'unreadable') {
    return [`Hermes could not read the last restart record (${FAILURE_TEXT[readback.reason]}): ${readback.path}`]
  }

  if (readback.status === 'invalid') {
    return [`The last restart record is not in a format Hermes can show: ${readback.path}`]
  }

  const { record } = readback
  const windows = record.windows === 1 ? '1 saved window' : `${record.windows} saved windows`
  const profile = record.profile === null ? 'for a profile the record does not name' : `for profile "${record.profile}"`

  return [
    `Last restart record: ${readback.path}`,
    `Requested ${record.requestedAt}, ${profile}.`,
    `${chatsAnswering(record.chatsMidTurn)} when it began; it lists ${windows} to reopen.`,
    ...(record.notCaptured.length > 0 ? [`Not in the record: ${record.notCaptured.join('; ')}.`] : []),
    'It records what was reported when that restart was requested. It does not bring any of that work back, and Hermes does not re-run it.'
  ]
}
