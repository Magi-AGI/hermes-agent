// S8 items 1 and 2, trace coverage: one send followed from the user's side to
// the real prompt.submit that delivers it. The item tests stop at a seam: item
// 1's drain tests use a stubbed submitText, and item 2's retarget tests stop
// once the send is back on its home queue. Here the real usePromptActions
// submit pipeline is wired into the real useBackgroundQueueDrain, as the shell
// wires them, and the only mock is the gateway itself.
//
// These are coverage tests of behaviour already implemented and already proven
// failing-first in the item tests. They are not RED tests.
import { act, cleanup, render, waitFor } from '@testing-library/react'
import type { MutableRefObject } from 'react'
import { useEffect, useRef } from 'react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { createClientSessionState } from '@/lib/chat-runtime'
import { $parkedQueueSessions, $queuedPromptsBySession, enqueueQueuedPrompt, getQueuedPrompts } from '@/store/composer-queue'
import { $sessions, setSessionsLoading } from '@/store/session'
import { clearAllSessionStates, publishSessionState } from '@/store/session-states'
import { $subagentsBySession, upsertSubagent } from '@/store/subagents'

import { useBackgroundQueueDrain } from './use-background-queue-drain'
import { usePromptActions } from './use-prompt-actions'
import { clearSingleFlightSessionResumeState } from './use-prompt-actions/single-flight-resume'
import type { SubmitTextOptions } from './use-prompt-actions/utils'

vi.mock('@/hermes', () => ({
  getProfiles: vi.fn(async () => ({ profiles: [] })),
  getSession: vi.fn(),
  PROMPT_SUBMIT_REQUEST_TIMEOUT_MS: 1_800_000,
  setApiRequestProfile: vi.fn(),
  transcribeAudio: vi.fn()
}))

const STORED_A = 'stored-trace-a'
const STORED_B = 'stored-trace-b'
const RUNTIME_A = 'rt-trace-a'

type Call = { method: string; params?: Record<string, unknown> }
type Submit = (text: string, options?: SubmitTextOptions) => Promise<boolean>

// The send side and the drain side of one window, sharing one runtime binding
// map, as the shell shares them. The user is on chat B by the time anything is
// queued, so the drain treats chat A's queue as a background queue.
function TraceHarness({
  activeSessionIdRef,
  onReady,
  requestGateway,
  runtimeIdByStoredSessionIdRef,
  selectedStoredSessionIdRef
}: {
  activeSessionIdRef: MutableRefObject<string | null>
  onReady: (submit: Submit) => void
  requestGateway: <T>(method: string, params?: Record<string, unknown>, timeoutMs?: number) => Promise<T>
  runtimeIdByStoredSessionIdRef: MutableRefObject<Map<string, string>>
  selectedStoredSessionIdRef: MutableRefObject<string | null>
}) {
  const busyRef = useRef(false)
  const stateRef = useRef(createClientSessionState(null))

  const actions = usePromptActions({
    activeSessionId: activeSessionIdRef.current,
    activeSessionIdRef,
    branchCurrentSession: async () => true,
    busyRef,
    createBackendSessionForSend: async () => null,
    getRoutedStoredSessionId: () => null,
    getRuntimeIdForStoredSession: storedSessionId => runtimeIdByStoredSessionIdRef.current.get(storedSessionId) ?? null,
    getRouteToken: () => 'token',
    handleSkinCommand: () => '',
    openMemoryGraph: () => undefined,
    refreshSessions: async () => undefined,
    requestGateway,
    resumeStoredSession: () => undefined,
    runtimeIdByStoredSessionIdRef,
    selectedStoredSessionIdRef,
    startFreshSessionDraft: () => undefined,
    sttEnabled: false,
    updateSessionState: (_sessionId, updater) => {
      stateRef.current = updater(stateRef.current)

      return stateRef.current
    }
  })

  useBackgroundQueueDrain({
    enabled: true,
    runtimeIdByStoredSessionIdRef,
    selectedStoredSessionId: STORED_B,
    submitText: actions.submitText
  })

  useEffect(() => {
    onReady(actions.submitText)
  }, [actions.submitText, onReady])

  return null
}

const submitsOf = (calls: Call[]) => calls.filter(call => call.method === 'prompt.submit').map(call => call.params)

describe('send reliability trace: a send followed to its delivery (S8 items 1 and 2)', () => {
  beforeEach(() => {
    clearSingleFlightSessionResumeState()
    clearAllSessionStates()
    setSessionsLoading(false)
  })

  afterEach(() => {
    cleanup()
    vi.restoreAllMocks()
    $queuedPromptsBySession.set({})
    $parkedQueueSessions.set({})
    $subagentsBySession.set({})
    $sessions.set([])
    setSessionsLoading(true)
    clearAllSessionStates()
    clearSingleFlightSessionResumeState()
  })

  it('item 2: a send the user moved away from mid-resume is delivered once, to the chat it was typed in, as a queued send', async () => {
    const calls: Call[] = []

    let releaseFirstResume: () => void = () => {}
    let resumes = 0
    const selectedStoredSessionIdRef: MutableRefObject<string | null> = { current: STORED_A }
    const activeSessionIdRef: MutableRefObject<string | null> = { current: null }
    const runtimeIdByStoredSessionIdRef = { current: new Map<string, string>() }

    const requestGateway = vi.fn(async (method: string, params?: Record<string, unknown>) => {
      calls.push({ method, params })

      if (method === 'session.resume') {
        resumes += 1

        if (resumes === 1) {
          await new Promise<void>(resolve => {
            releaseFirstResume = resolve
          })

          // The user moves to chat B while chat A is still resuming this send.
          selectedStoredSessionIdRef.current = STORED_B
        }

        return { session_id: RUNTIME_A } as never
      }

      return {} as never
    }) as <T>(method: string, params?: Record<string, unknown>) => Promise<T>

    let submit: Submit | null = null
    render(
      <TraceHarness
        activeSessionIdRef={activeSessionIdRef}
        onReady={s => (submit = s)}
        requestGateway={requestGateway}
        runtimeIdByStoredSessionIdRef={runtimeIdByStoredSessionIdRef}
        selectedStoredSessionIdRef={selectedStoredSessionIdRef}
      />
    )
    await waitFor(() => expect(submit).not.toBeNull())

    let accepted: boolean | undefined

    await act(async () => {
      const sending = submit!('typed in A, then moved to B', { composerScope: STORED_A })
      await waitFor(() => expect(resumes).toBe(1))
      releaseFirstResume()
      accepted = await sending
    })

    expect(accepted).toBe(true)

    // The drain delivers it: one prompt.submit, to chat A's runtime, flagged as a queued "run after" send.
    await waitFor(() => expect(submitsOf(calls)).toHaveLength(1))
    expect(submitsOf(calls)[0]).toMatchObject({
      queued: true,
      session_id: RUNTIME_A,
      text: 'typed in A, then moved to B'
    })
    await waitFor(() => expect(getQueuedPrompts(STORED_A)).toEqual([]))
    expect(getQueuedPrompts(STORED_B)).toEqual([])

    // Delivered exactly once: nothing further reaches the gateway.
    await act(async () => {
      await new Promise(resolve => setTimeout(resolve, 100))
    })
    expect(submitsOf(calls)).toHaveLength(1)
  })

  it('item 1: a send queued behind a delegation reaches the gateway only after the delegated work finishes', async () => {
    const calls: Call[] = []

    const requestGateway = vi.fn(async (method: string, params?: Record<string, unknown>) => {
      calls.push({ method, params })

      return {} as never
    }) as <T>(method: string, params?: Record<string, unknown>) => Promise<T>

    // Chat A's own turn has settled, but a helper it delegated is still running.
    const runtimeIdByStoredSessionIdRef = { current: new Map([[STORED_A, RUNTIME_A]]) }
    publishSessionState(RUNTIME_A, createClientSessionState(STORED_A))
    upsertSubagent(RUNTIME_A, { status: 'running', subagent_id: 'helper' }, true, 'subagent.start')
    enqueueQueuedPrompt(STORED_A, { attachments: [], text: 'after the delegation' })

    render(
      <TraceHarness
        activeSessionIdRef={{ current: null }}
        onReady={() => undefined}
        requestGateway={requestGateway}
        runtimeIdByStoredSessionIdRef={runtimeIdByStoredSessionIdRef}
        selectedStoredSessionIdRef={{ current: STORED_B }}
      />
    )

    await act(async () => {
      await new Promise(resolve => setTimeout(resolve, 100))
    })

    // Held: nothing reaches the gateway while the helper runs.
    expect(submitsOf(calls)).toEqual([])
    expect(getQueuedPrompts(STORED_A).map(entry => entry.text)).toEqual(['after the delegation'])

    act(() => {
      upsertSubagent(RUNTIME_A, { status: 'completed', subagent_id: 'helper' }, false, 'subagent.complete')
    })

    await waitFor(() => expect(submitsOf(calls)).toHaveLength(1))
    expect(submitsOf(calls)[0]).toMatchObject({ queued: true, session_id: RUNTIME_A, text: 'after the delegation' })
    await waitFor(() => expect(getQueuedPrompts(STORED_A)).toEqual([]))
  })
})
