/**
 * S5 live smoke: ONE real, read-only commit read on this Windows machine, through the production collector
 * (hidden PowerShell, no window). Opt-in only — set HERMES_HOST_COMMIT_LIVE=1 on win32 — so suites never run it.
 * It allocates nothing and changes nothing; it only checks the real reading has the shape the monitor relies on.
 */

import assert from 'node:assert/strict'
import { execFile } from 'node:child_process'

import { test } from 'vitest'

import { type HostCommitExecFile, readHostCommitViaPowerShell } from './host-commit-pressure'

const LIVE = process.platform === 'win32' && process.env.HERMES_HOST_COMMIT_LIVE === '1'

test.skipIf(!LIVE)('one real commit read: system commit and per-process private commit, hidden', async () => {
  const spawned: Array<{ file: string; windowsHide: unknown }> = []

  const recordingExecFile: HostCommitExecFile = (file, args, options, callback) => {
    spawned.push({ file, windowsHide: (options as { windowsHide?: unknown }).windowsHide })

    return execFile(file, args, options, callback)
  }

  const started = Date.now()
  const read = await readHostCommitViaPowerShell({ execFile: recordingExecFile })
  const elapsedMs = Date.now() - started

  assert.equal(spawned.length, 1)
  assert.equal(spawned[0].windowsHide, true)
  assert.equal(read.commit.ok, true, JSON.stringify(read.commit))

  // assert.equal above already narrowed read.commit to its ok branch.
  if (read.consumers.ok === false) {
    assert.fail(`consumer detail unavailable: ${read.consumers.reason}`)
  }

  const { committedBytes, limitBytes } = read.commit
  assert.ok(committedBytes > 0 && committedBytes <= limitBytes)
  assert.ok(read.consumers.top.length > 0)

  for (const consumer of read.consumers.top) {
    assert.deepEqual(Object.keys(consumer).sort(), ['name', 'privateCommitBytes', 'processCount'])
    assert.ok(consumer.processCount >= 1 && consumer.privateCommitBytes > 0)
    assert.doesNotMatch(consumer.name, /[\\/]/)
  }

  // Numbers only (no process names) in the log.
  console.log(
    `[S5 live smoke] commit ${((committedBytes / limitBytes) * 100).toFixed(1)}% of ${(limitBytes / 1024 ** 3).toFixed(1)} GB; ` +
      `${read.consumers.top.length} top consumers; read took ${elapsedMs} ms`
  )
})
