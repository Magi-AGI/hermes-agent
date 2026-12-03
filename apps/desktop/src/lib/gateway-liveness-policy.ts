/**
 * Liveness-probe force-close policy for the primary gateway socket (#95327).
 *
 * Why this exists
 * ───────────────
 * Every window-lifecycle recovery signal (power resume, network online,
 * focus, visibility) nudges `reconnectNow()`. When the socket still reports
 * open, that path probes liveness with a short-bounded ping and FORCE-CLOSES
 * the socket when the ping times out — "a half-open TCP connection must not
 * swallow the user's next submit".
 *
 * A ping timeout proves a dead TRANSPORT, but it also fires for a live,
 * BUSY backend: a long silent tool call (a quiet build, an OCR worker, a
 * large download) starves the gateway's event loop past the 5s probe budget
 * (#74874's GIL-stall family, amplified on Windows by AV/filter-driver
 * latency). Tearing down the renderer↔backend WebSocket at that moment is a
 * false kill: the gateway sees its client vanish mid-turn, the
 * `ws_orphan_reap` grace expires, and the running turn is interrupted into a
 * bare "Operation interrupted." placeholder — the exact #95327 report.
 *
 * Policy
 * ──────
 * While ANY session still reports working (`$workingSessionIds`), backend
 * silence is EXPECTED, so a probe timeout is inconclusive rather than proof
 * of death. The first such timeout is deferred: keep the socket and schedule
 * one bounded re-probe instead. Only when the failure STREAK reaches
 * `LIVENESS_PROBE_FAILURE_STREAK` (the re-probe also went unanswered — or no
 * turn is in flight at all) do we treat the socket as genuinely dead and let
 * the normal close→backoff→redial machinery take over. Worst case this adds
 * one re-probe interval to genuine-dead detection; it removes the mid-turn
 * teardown entirely for busy-but-healthy backends.
 *
 * What the probe sends matters as much as how its failures are counted; both
 * sockets send the same one (probeGatewayLiveness, below).
 *
 * Electron-free so both halves are assertable directly: the streak policy is
 * pure, and the probe needs only an object with `request`.
 */

/** Ping budget for a liveness probe (primary and secondary sockets share it). */
export const LIVENESS_PROBE_TIMEOUT_MS = 5_000

/** Consecutive unanswered probes tolerated while work is in flight. */
export const LIVENESS_PROBE_FAILURE_STREAK = 2

/** How long after a deferred probe we try again (bounded, coalesced). */
export const LIVENESS_REPROBE_DELAY_MS = 3_000

export interface LivenessForceCloseInput {
  /**
   * How many sessions currently report working (mid-turn). Zero means no
   * turn is riding this socket, so silence has no innocent explanation.
   */
  workingSessionCount: number
  /**
   * Length of the CURRENT unanswered-probe streak, INCLUDING the failure
   * being decided (first failure = 1).
   */
  consecutiveFailures: number
}

export type LivenessForceCloseReason = 'in-flight-work-deferred' | 'failure-streak-exhausted' | 'no-in-flight-work'

export interface LivenessForceCloseDecision {
  close: boolean
  reason: LivenessForceCloseReason
}

/**
 * Decide whether one liveness-probe failure should force the socket down.
 *
 * - No work in flight            → close immediately (unchanged legacy shape:
 *                                  a dead idle socket buys nothing by waiting).
 * - Work in flight, streak < max → keep the socket; the caller schedules a
 *                                  bounded re-probe ('in-flight-work-deferred').
 * - Work in flight, streak ≥ max → close anyway ('failure-streak-exhausted'):
 *                                  a persistently unresponsive socket must
 *                                  still be rebuilt, never trusted forever.
 */
export function decideLivenessForceClose(input: LivenessForceCloseInput): LivenessForceCloseDecision {
  const workingSessionCount = Math.max(0, Math.floor(input.workingSessionCount))
  const consecutiveFailures = Math.max(1, Math.floor(input.consecutiveFailures))

  if (workingSessionCount > 0 && consecutiveFailures < LIVENESS_PROBE_FAILURE_STREAK) {
    return { close: false, reason: 'in-flight-work-deferred' }
  }

  return workingSessionCount > 0
    ? { close: true, reason: 'failure-streak-exhausted' }
    : { close: true, reason: 'no-in-flight-work' }
}

/** Anything that sends one JSON-RPC request under a deadline. */
export interface LivenessProbeTarget {
  request(method: string, params: Record<string, unknown>, timeoutMs: number): Promise<unknown>
}

/**
 * One liveness probe: a single `gateway.ping` bounded by
 * LIVENESS_PROBE_TIMEOUT_MS, with no fallback to the plain `ping` method.
 *
 * The backend's WebSocket reader answers `gateway.ping` itself, before any
 * dispatch (tui_gateway/ws.py). A plain `ping` goes to the ingress worker
 * pool that every connection shares, so while other windows' requests hold
 * all of its workers it waits past the budget and a live backend reads as
 * dead: the probe force-closes a healthy socket, and mid-turn that
 * orphan-reaps the turn. This removes that false failure and no other: the
 * probe still goes unanswered while this connection's reader waits on its
 * own request, or while the backend's event loop is stalled.
 *
 * It fails with the request channel's own errors: a plain Error on timeout,
 * and a JsonRpcGatewayError with code -32601 from a backend that predates
 * `gateway.ping`, which both callers treat as alive.
 */
export function probeGatewayLiveness(target: LivenessProbeTarget): Promise<unknown> {
  return target.request('gateway.ping', {}, LIVENESS_PROBE_TIMEOUT_MS)
}
