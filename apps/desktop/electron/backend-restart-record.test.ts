import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'

import { afterEach, describe, expect, it, vi } from 'vitest'

import { restartRecordText } from './backend-restart-control'
import { readBackendRestartRecord, readRecordText, restartRecordLines } from './backend-restart-record'

// Q7C: the restart record is read back by trusted main only. Every file here lives in a temp dir made for the test;
// nothing reads the real userData record. Real-file cases use readRecordText, the reader main.ts wires in.

const promises = /\b(preserved|will be kept|will be saved|is saved|are saved|recovered|resumed)\b/i
const work = { count: 6, titles: ['Plan the move', 'Fix CI', 'Draft memo', 'Audit logs', 'Ship notes'] }

const restart = {
  requestedAt: Date.parse('2026-11-30T17:02:54.000Z'),
  sessions: [],
  windows: [{ sessionId: 'session-secret-1', windowId: 'window-secret-1' }, { windowId: 'window-secret-2' }]
}

const written = () => restartRecordText(restart, work, 'default')
const source = (file: string) => fs.readFileSync(path.join(__dirname, file), 'utf8').replace(/\r\n/g, '\n')
const dirs: string[] = []

function recordFile(text?: string): string {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'hermes-q7c-'))
  const file = path.join(dir, 'backend-restart-record.json')

  dirs.push(dir)

  if (text !== undefined) {
    fs.writeFileSync(file, text)
  }

  return file
}

afterEach(() => {
  for (const dir of dirs.splice(0)) {
    fs.rmSync(dir, { force: true, recursive: true })
  }
})

describe('readBackendRestartRecord (Q7C)', () => {
  it('reads back a record the control wrote: its location, then only metadata and counts', async () => {
    const file = recordFile(written())
    const readback = await readBackendRestartRecord(file, readRecordText)

    expect(readback).toEqual({
      path: file,
      record: {
        chatsMidTurn: 6,
        notCaptured: ['session ids of the chats mid-turn', 'running helper agents (subagents)'],
        profile: 'default',
        requestedAt: '2026-11-30T17:02:54.000Z',
        sessions: 0,
        windows: 2
      },
      status: 'recorded'
    })

    // Titles came from every window and profile; window and session ids stay on disk too.
    const shown = JSON.stringify(readback)

    for (const secret of [...work.titles, 'window-secret-1', 'window-secret-2', 'session-secret-1']) {
      expect(shown).not.toContain(secret)
    }
  })

  it('reports no record, not an error, when nothing is there', async () => {
    const file = recordFile()

    await expect(readBackendRestartRecord(file, readRecordText)).resolves.toEqual({ path: file, status: 'none' })
  })

  it('reports a record it cannot read by class, from the error code, never with the OS message', async () => {
    const folder = recordFile()

    fs.mkdirSync(folder)

    await expect(readBackendRestartRecord(folder, readRecordText)).resolves.toEqual({
      path: folder,
      reason: 'not-a-file',
      status: 'unreadable'
    })

    const at = 'C:/userData/backend-restart-record.json'

    const cases: [string, string][] = [
      ['EACCES', 'permission'],
      ['EPERM', 'permission'],
      ['EBUSY', 'busy'],
      ['EIO', 'io']
    ]

    for (const [code, reason] of cases) {
      // The message names another code and a private path: only the code decides, and the message never leaves.
      const error = Object.assign(new Error('ENOENT: no such file, open C:\\Users\\someone\\secret.json'), { code })
      const readback = await readBackendRestartRecord(at, vi.fn(() => Promise.reject(error)))

      expect(readback).toEqual({ path: at, reason, status: 'unreadable' })
      expect(JSON.stringify(readback)).not.toContain('someone')
    }
  })

  it('refuses a file too large to be a record without reading it into memory', async () => {
    const file = recordFile('x'.repeat(1024 * 1024 + 1))

    await expect(readBackendRestartRecord(file, readRecordText)).resolves.toEqual({
      path: file,
      reason: 'too-large',
      status: 'unreadable'
    })
  })

  it('gives up on a read that does not finish, so the confirm is never held open by it', async () => {
    const at = 'C:/userData/backend-restart-record.json'
    const never = () => new Promise<string>(() => undefined)

    await expect(readBackendRestartRecord(at, never, 10)).resolves.toEqual({
      path: at,
      reason: 'timeout',
      status: 'unreadable'
    })
  }, 2000)

  it('reports a file that reads but is not the version-1 record as invalid, not as a record', async () => {
    const valid = JSON.parse(written())

    const broken = [
      '{ not json',
      '[]',
      JSON.stringify({ ...valid, version: 2 }),
      JSON.stringify({ ...valid, requestedAt: 'yesterday' }),
      // Date.parse takes these, but restartRecordText only ever writes Date#toISOString.
      JSON.stringify({ ...valid, requestedAt: 'Jan 1 2026' }),
      JSON.stringify({ ...valid, requestedAt: '1' }),
      JSON.stringify({ ...valid, requestedAt: '2026-11-30' }),
      JSON.stringify({ ...valid, chatsMidTurn: undefined }),
      JSON.stringify({ ...valid, chatsMidTurn: { count: -1, titles: [] } }),
      JSON.stringify({ ...valid, chatsMidTurn: { count: 1, titles: [42] } }),
      JSON.stringify({ ...valid, sessions: [null] }),
      JSON.stringify({ ...valid, windows: {} }),
      JSON.stringify({ ...valid, windows: [null] }),
      JSON.stringify({ ...valid, windows: [{}] }),
      JSON.stringify({ ...valid, notCaptured: [1] }),
      // Notes reach a native dialog: no line breaks, blanks, bidirectional overrides, or more than eight of them.
      JSON.stringify({ ...valid, notCaptured: ['line one\nline two'] }),
      JSON.stringify({ ...valid, notCaptured: ['   '] }),
      JSON.stringify({ ...valid, notCaptured: ['\u202espoof'] }),
      JSON.stringify({ ...valid, notCaptured: Array.from({ length: 9 }, () => 'note') })
    ]

    for (const text of broken) {
      const file = recordFile(text)

      await expect(readBackendRestartRecord(file, readRecordText)).resolves.toEqual({ path: file, status: 'invalid' })
    }
  })

  it('reports the profile as unknown when the record does not name one it can show, and never guesses', async () => {
    const valid = JSON.parse(written())
    const backends = [undefined, {}, { profile: '   ' }, { profile: 42 }, { profile: 'x'.repeat(65) }, { profile: 'a\u202eb' }]

    for (const backend of backends) {
      const readback = await readBackendRestartRecord(recordFile(JSON.stringify({ ...valid, backend })), readRecordText)

      expect(readback).toMatchObject({ record: { profile: null }, status: 'recorded' })
    }
  })

  it('says each outcome differently, with the location, and claims nothing the record cannot show', () => {
    const at = 'C:/userData/backend-restart-record.json'

    const record = {
      chatsMidTurn: 6,
      notCaptured: ['running helper agents (subagents)'],
      profile: null,
      requestedAt: '2026-11-30T17:02:54.000Z',
      sessions: 0,
      windows: 2
    }

    const copies = {
      invalid: restartRecordLines({ path: at, status: 'invalid' }).join('\n'),
      none: restartRecordLines({ path: at, status: 'none' }).join('\n'),
      recorded: restartRecordLines({ path: at, record, status: 'recorded' }).join('\n'),
      unreadable: restartRecordLines({ path: at, reason: 'permission', status: 'unreadable' }).join('\n')
    }

    expect(new Set(Object.values(copies)).size).toBe(4)

    for (const copy of Object.values(copies)) {
      expect(copy).toContain(at)
      expect(copy).not.toMatch(promises)
    }

    // ENOENT shows only that no record is there now, not that no restart was ever recorded.
    expect(copies.none).toContain('There is no backend restart record right now.')
    expect(copies.none).not.toContain('has been recorded')
    expect(copies.unreadable).toContain('could not read the last restart record (permission was denied)')
    expect(copies.invalid).toContain('not in a format Hermes can show')
    expect(copies.recorded).toContain('6 chats were answering when it began')
    expect(copies.recorded).toContain('for a profile the record does not name')
    // The record is written before anything stops and stays when stopping fails: it cannot show that anything stopped.
    expect(copies.recorded).toContain('It records what was reported when that restart was requested.')
    expect(copies.recorded).not.toContain('what that restart stopped')
    expect(copies.recorded).toContain('does not bring any of that work back')
  })

  it('stays read-only and Electron-free, and nothing about the record crosses IPC', () => {
    expect(source('backend-restart-record.ts')).not.toMatch(
      /from 'electron'|\bshell\b|openPath|openExternal|showItemInFolder|BrowserWindow|writeFile|unlink|rename/
    )

    const main = source('main.ts')

    // Main resolves the path itself and reads it with the bounded reader; the renderer passes nothing.
    expect(main).toMatch(/readLastRecord: \(\) =>\s*readBackendRestartRecord\(BACKEND_RESTART_RECORD_PATH, readRecordText\)/)
    expect(main).toMatch(/recordLocation: BACKEND_RESTART_RECORD_PATH/)
    expect(main).not.toMatch(/ipcMain\.handle\('[^']*restart-record/)
    expect(source('preload.ts')).not.toMatch(/restart-record|RestartRecord/i)
  })
})
