import { computed } from 'nanostores'

import { $sessions, idsShareLineage } from './session'
import { $sessionStates, $workingSessionIds, storedSessionIdForRuntimeId } from './session-states'
import { $subagentsBySession, activeSubagentCount, type SubagentProgress } from './subagents'

export interface BackgroundResume {
  /** Running/queued background children belonging to this runtime session. */
  count: number
}

/** Background work outlives its spawning turn. The owning view gates this
 * signal on its own busy state; global focus and raw stream text are unrelated. */
export function sessionBackgroundResume(sessionId: null | string) {
  const $count = computed($subagentsBySession, bySession =>
    sessionId ? activeSubagentCount(bySession[sessionId] ?? []) : 0
  )

  // Stream frames must not repaint a count-only notice.
  return computed($count, (count): BackgroundResume | null => (count ? { count } : null))
}

/**
 * Whether a queue's session is waiting on delegated children: a child of any
 * runtime in its lineage is still queued or running. Their completion reaches
 * the parent as a new turn, so a queued send fired now would race that turn.
 * Subagents are keyed by RUNTIME id and queues by stored/lineage id
 * (composer/index.tsx), so each runtime key is translated the way
 * $workingSessionIds translates it, then compared across the lineage.
 */
export function queueSessionAwaitsDelegation(
  sessionKey: string,
  bySession: Record<string, SubagentProgress[]> = $subagentsBySession.get()
): boolean {
  const sessions = $sessions.get()
  const states = $sessionStates.get()

  return Object.entries(bySession).some(
    ([runtimeId, children]) =>
      activeSubagentCount(children) > 0 &&
      idsShareLineage(
        sessionKey,
        states[runtimeId]?.storedSessionId ?? storedSessionIdForRuntimeId(runtimeId) ?? runtimeId,
        sessions
      )
  )
}

/**
 * Whether a queue's session is held right now: mid-turn, or waiting on
 * delegated children. Read live from the stores, so a drain whose send just
 * came back refused can tell a lost race (a turn started meanwhile, typically
 * an async delegation's completion) from a real failure. A lost race must not
 * spend the retry budget, or a few of them strand a send the user queued.
 */
export function queueSessionHeld(sessionKey: string): boolean {
  const sessions = $sessions.get()

  return (
    $workingSessionIds.get().some(workingId => idsShareLineage(sessionKey, workingId, sessions)) ||
    queueSessionAwaitsDelegation(sessionKey)
  )
}
