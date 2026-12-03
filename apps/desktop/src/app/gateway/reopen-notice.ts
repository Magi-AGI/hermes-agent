// S3: what the user sees about reopen work left unfinished by an earlier run,
// and about a "Retry remaining windows" that was refused. Main never resumes on
// its own (electron/reopen-cursor.ts); this offers the retry and explains a
// refusal in fixed copy, never with the raw error text main logs.
import { translateNow } from '@/i18n'
import type { NotificationInput } from '@/store/notifications'

export type PendingSessionReopen =
  | { count: number; kind: 'pending' }
  | { kind: 'exhausted'; max: number }
  | { kind: 'layout-unreadable' }
  | { kind: 'unreadable' }
  | null

export interface SessionReopenResumeResult {
  error?: string
  max?: number
  ok: boolean
  reason?: 'exhausted' | 'layout-unreadable' | 'nothing' | 'persist-failed' | 'unreadable'
}

export interface SessionReopenHalt {
  kind?: 'persist' | 'skipped'
  profile: null | string
  reason?: string
  restoredCount: number
  totalCount: number
}

const NOTICE_ID = 'session-reopen'

/** The halted-reopen warning's text. Neither a halt on unsaveable progress nor
 *  one holding only windows that were slow on a healthy backend is a backend
 *  that stopped responding. */
export function haltedReopenMessage(halt: SessionReopenHalt): string {
  if (halt.kind === 'persist') {
    return translateNow('boot.errors.reopenPersistFailedMessage')
  }

  if (halt.kind === 'skipped') {
    return translateNow('boot.errors.reopenSkippedMessage', halt.restoredCount, halt.totalCount)
  }

  return translateNow('boot.errors.reopenHaltedMessage', halt.restoredCount, halt.totalCount, halt.profile || 'default')
}

export function pendingReopenNotice(status: PendingSessionReopen, retry: () => void): NotificationInput | null {
  if (!status) {
    return null
  }

  const title = translateNow('boot.errors.reopenInterruptedTitle')

  switch (status.kind) {
    case 'pending':
      return {
        id: NOTICE_ID,
        kind: 'warning',
        title,
        message: translateNow('boot.errors.reopenInterruptedMessage', status.count),
        durationMs: 0,
        action: { label: translateNow('boot.errors.reopenHaltedRetry'), onClick: retry }
      }

    case 'exhausted':
      return {
        id: NOTICE_ID,
        kind: 'warning',
        title,
        message: translateNow('boot.errors.reopenExhaustedMessage', status.max),
        durationMs: 0
      }

    case 'unreadable':
      return {
        id: NOTICE_ID,
        kind: 'warning',
        title,
        message: translateNow('boot.errors.reopenUnreadableMessage'),
        durationMs: 0
      }

    // The remainder is kept; the saved windows may be readable again later.
    case 'layout-unreadable':
      return {
        id: NOTICE_ID,
        kind: 'warning',
        title,
        message: translateNow('boot.errors.reopenLayoutUnreadableMessage'),
        durationMs: 0,
        action: { label: translateNow('boot.errors.reopenHaltedRetry'), onClick: retry }
      }
  }
}

function refusalMessage(result: SessionReopenResumeResult): string {
  switch (result.reason) {
    case 'unreadable':
      return translateNow('boot.errors.reopenUnreadableMessage')

    case 'exhausted':
      return translateNow('boot.errors.reopenExhaustedMessage', result.max ?? 0)

    case 'nothing':
      return translateNow('boot.errors.reopenNothingMessage')

    case 'layout-unreadable':
      return translateNow('boot.errors.reopenLayoutUnreadableMessage')

    case 'persist-failed':
      return translateNow('boot.errors.reopenPersistFailedMessage')

    default:
      return translateNow('boot.errors.reopenRetryFailedMessage')
  }
}

/** The "Retry remaining windows" click: a refused or failed retry is shown, never dropped. */
export async function retrySessionReopen(
  resume: (() => Promise<SessionReopenResumeResult>) | undefined,
  show: (notice: NotificationInput) => void
): Promise<void> {
  let result: SessionReopenResumeResult

  try {
    result = resume ? await resume() : { ok: false }
  } catch {
    result = { ok: false }
  }

  if (!result.ok) {
    show({
      id: NOTICE_ID,
      kind: 'warning',
      title: translateNow('boot.errors.reopenRetryFailedTitle'),
      message: refusalMessage(result),
      durationMs: 0
    })
  }
}
