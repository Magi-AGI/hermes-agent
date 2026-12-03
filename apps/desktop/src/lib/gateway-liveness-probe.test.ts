import { JsonRpcGatewayError, JsonRpcRequestChannel } from '@hermes/shared'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { LIVENESS_PROBE_TIMEOUT_MS, probeGatewayLiveness } from './gateway-liveness-policy'
import { isMissingRpcMethod } from './gateway-rpc'

// Contract of the liveness probe both desktop call sites share (Track 2 item 2.1), driven through
// the REAL request channel so its own deadline and error mapping are what is exercised: one
// request, bounded by the policy budget, and a -32601 answer delivered as the typed error the
// callers' "older backend, still alive" branches recognise — use-gateway-boot checks
// `instanceof JsonRpcGatewayError && code === -32601`, store/gateway checks isMissingRpcMethod.
// Red on the base commit only because the export does not exist yet: this file pins the contract;
// the behavioural red lives in the two call-site tests.

function attachedChannel() {
  const channel = new JsonRpcRequestChannel({ requestIdPrefix: 'probe-' })
  const sent: { id: string; method: string }[] = []

  channel.attach({ send: text => void sent.push(JSON.parse(text) as { id: string; method: string }) })

  return { channel, sent }
}

beforeEach(() => {
  vi.useFakeTimers()
})

afterEach(() => {
  vi.useRealTimers()
})

describe('probeGatewayLiveness', () => {
  it('rejects an unanswered probe exactly at the policy budget, after a single request', async () => {
    const { channel, sent } = attachedChannel()
    let outcome: unknown = 'pending'

    void probeGatewayLiveness(channel).then(
      () => {
        outcome = 'answered'
      },
      (error: unknown) => {
        outcome = error
      }
    )

    expect(sent).toHaveLength(1)

    await vi.advanceTimersByTimeAsync(LIVENESS_PROBE_TIMEOUT_MS - 1)
    expect(outcome).toBe('pending')

    await vi.advanceTimersByTimeAsync(1)
    expect(outcome).toBeInstanceOf(Error)
    // A timeout must never read as "older backend, still alive" to either caller.
    expect(outcome).not.toBeInstanceOf(JsonRpcGatewayError)
    expect(isMissingRpcMethod(outcome)).toBe(false)
    expect(sent).toHaveLength(1)
  })

  it('settles on a late -32601 as the typed error both callers recognise, with no second request', async () => {
    const { channel, sent } = attachedChannel()

    const settled = probeGatewayLiveness(channel).then(
      () => 'answered' as const,
      (error: unknown) => error
    )

    await vi.advanceTimersByTimeAsync(LIVENESS_PROBE_TIMEOUT_MS - 100)
    channel.handleFrame(
      JSON.stringify({ jsonrpc: '2.0', id: sent[0].id, error: { code: -32601, message: 'unknown method' } })
    )

    const error = await settled

    expect(error).toBeInstanceOf(JsonRpcGatewayError)
    expect((error as JsonRpcGatewayError).code).toBe(-32601)
    expect(isMissingRpcMethod(error)).toBe(true)
    expect(sent).toHaveLength(1)

    await vi.advanceTimersByTimeAsync(LIVENESS_PROBE_TIMEOUT_MS)
    expect(sent).toHaveLength(1)
  })
})
